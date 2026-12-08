# In-app updates design

- Status: approved for implementation planning
- Date: 2026-12-07
- Branch: `in-app-updates`
- Target version: `1.8.0`

## Context

VardiaShift is distributed through GitHub Releases. The release workflow
currently publishes three files:

- `VardiaShift-Setup-Windows-x64.exe`
- `VardiaShift-Windows-x64.zip`
- `VardiaShift-Linux-x64.tar.gz`

The only way to update today is to visit the release page, download the
installer, close the app, and run the installer by hand. The request is to
let VardiaShift check GitHub itself and install a newer Windows release from
inside the app.

The updater must not touch attendance data. It must not require a new runtime
dependency. It must remain safe when the network is unavailable, when GitHub
changes its response, and when a download is incomplete or corrupted.

## Goal

Give the administrator a clear update option that:

1. Checks the stable releases of this repository.
2. Shows when a newer version is available.
3. Downloads the exact Windows installer for that release.
4. Verifies the download before running it.
5. Creates a database backup.
6. Opens the normal installer, closes VardiaShift, and lets the installer
   replace the application files.
7. Preserves all data in the user data directory.

## Non-goals

- Automatically updating Linux installations.
- Delta updates or patch-only downloads.
- A beta or preview update channel.
- Silent updates without an administrator action.
- Code signing. Windows may still show its normal warning for unsigned files.
- Updating a development checkout. Installation is limited to packaged
  Windows builds.
- Auto-rollback after a failed install.

## Important rollout note

Version `1.7.0` does not contain updater code. The first release that includes
this feature, `1.8.0`, must be installed manually once from the GitHub release
page. After that, a later release can be installed from inside VardiaShift.

## Decisions

- Support Windows installation first.
- Linux and development builds may check for updates and open the release
  page, but must not replace application files.
- Check automatically after sign-in, and provide a manual Check now button.
- Use the normal Inno Setup installer with its visible UI.
- Require a SHA-256 checksum for automatic installation.
- Create a database backup before launching the installer.
- Use Python's standard library only.
- Do not create a new update service dependency in the status bar or require
  an internet connection for normal app use.

## User experience

### Automatic check

After the main administrator window appears, VardiaShift starts one background
check if all of these are true:

- the app is a packaged build,
- the `update_check_on_start` setting is on,
- no update check is already running.

The check does not block the interface. If it finds a newer version, a single
dialog appears with the version, a short release summary, and two actions:

- **Open Updates**
- **Later**

Choosing **Later** dismisses the dialog for that session. The Updates tab still
shows the available update. A new check happens on the next launch.

### Manual check

**Settings > Updates** contains:

- current installed version,
- latest version and release date when known,
- **Check for updates** button,
- release notes,
- download progress,
- **Download and install** button when a verified installer is ready,
- **Open release page** link,
- **Check for updates when VardiaShift starts** checkbox.

The check and download buttons are disabled while their operation is running.
The status area uses plain, specific messages rather than raw exception text.

### Download and install

When the administrator chooses **Download and install**:

1. The app downloads the installer to the user data folder.
2. Progress is shown.
3. SHA-256 is verified.
4. VardiaShift creates a database backup with the label `pre-update`.
5. The administrator confirms the install.
6. VardiaShift launches the normal installer and quits cleanly.
7. The installer replaces the application files and offers its normal Finish
   action. Its existing post-install entry launches VardiaShift again.

If the backup fails, the administrator is warned and must explicitly choose
whether to continue. If the installer cannot be launched, VardiaShift stays
open, shows the saved installer path, and does not quit.

### Linux and development builds

On Linux or when `sys.frozen` is false:

- checking works,
- the latest release and notes are shown,
- the action is **Open release page** instead of **Download and install**,
- no downloaded file is executed.

This keeps the first release honest about its support boundary while still
helping portable Linux users find the new archive.

## Architecture

### New service

Create `app/services/update_service.py`.

The service is synchronous and testable without Qt or a real network. It owns:

- the fixed repository name,
- the GitHub latest-release endpoint,
- release parsing,
- version comparison,
- platform asset selection,
- download streaming,
- checksum verification.

Suggested public API:

```python
class UpdateError(RuntimeError):
    """A friendly, displayable update failure."""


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


class UpdateService:
    def __init__(self, paths, current_version=APP_VERSION, opener=None): ...

    def latest_update(self) -> UpdateInfo | None: ...

    def download_installer(
        self,
        update: UpdateInfo,
        progress: Callable[[int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Path: ...
```

`opener` exists so tests can pass a fake HTTP function. Production uses
`urllib.request.urlopen`.

The service also exposes small helpers for version parsing and checksum file
parsing so they can be tested directly.

### GitHub release contract

Request:

```text
GET https://api.github.com/repos/YourGuyBored/VardiaShift/releases/latest
Accept: application/vnd.github+json
User-Agent: VardiaShift/<current version>
```

The response is read for:

- `tag_name`
- `name`
- `body`
- `html_url`
- `published_at`
- `draft`
- `prerelease`
- `assets[].name`
- `assets[].browser_download_url`
- `assets[].size`

Validation:

- reject drafts and prereleases,
- require an `https://` release page,
- require a tag that parses as `vMAJOR.MINOR.PATCH`,
- select the exact asset named `VardiaShift-Setup-Windows-x64.exe`,
- select the exact checksum asset named
  `VardiaShift-Setup-Windows-x64.exe.sha256`,
- never use a release asset name as a local path.

If the tag is not newer than `APP_VERSION`, return `None`.

### Version comparison

Support tags such as `v1.8.0`, `1.8.0`, and `v1.8.0.1`. Compare numeric parts
left to right. Missing parts count as zero. A tag that cannot be parsed is a
clear error rather than an update offer.

GitHub's `latest` endpoint already excludes prereleases and drafts. The updater
still rejects them defensively.

### Download and checksum

- Download to `AppPaths.updates_dir`, a new writable directory next to the
  existing data folders.
- Use a fixed filename for the Windows installer.
- Stream in bounded chunks, for example 64 KiB.
- Write to a `.part` file and rename only after the checksum passes.
- Enforce the size reported by GitHub when it is greater than zero.
- Apply a short read timeout.
- Cancel leaves no partial file.
- Delete an older installer before starting a new download.
- Fetch the checksum asset from the same release and parse either a bare
  lowercase hash or the usual `<hash>  <filename>` form.
- A missing checksum blocks automatic installation. The UI offers the release
  page instead of running an unverified file.

The checksum protects against a corrupted or truncated download. It does not
replace code signing, because the checksum and installer come from the same
release. HTTPS and repository ownership remain the trust anchor. The updater
rejects any asset URL that is not HTTPS and rejects a download response whose
final URL is not HTTPS.

### Install flow

Installation is allowed only when:

- `sys.platform` starts with `win32`,
- `is_frozen()` is true,
- a Windows installer asset exists,
- the downloaded file passed checksum verification.

Create a backup:

```python
context.backups.create_backup(
    admin_username=context.current_username,
    label="pre-update",
)
```

Launch the installer with the normal UI and Inno Setup's close/restart flags:

```text
VardiaShift-Setup-Windows-x64.exe /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS
```

The process must be started detached so it survives the app quitting. After a
successful launch, use the existing application shutdown path, which stops the
kiosk and phone service and closes the database. Do not invent a second
shutdown path.

The installer already has an unchecked desktop-shortcut task and a post-install
launch entry. It keeps its normal visible behaviour, including any Windows
unsigned-file warning.

### Threading and UI lifetime

Qt work must stay off the GUI thread:

- `UpdateCheckWorker(QThread)` calls `latest_update()`.
- `UpdateDownloadWorker(QThread)` calls `download_installer()`.
- Workers are owned by the widget or window that starts them.
- Closing the settings page cancels a download and waits for the worker before
  deleting it.
- A second check or download is rejected while one is active.

The service remains usable without Qt, so unit tests do not need event loops.

### Composition

Add `self.updates = UpdateService(self.paths)` to `ApplicationContext`, next to
the existing backup and QR services. The UI uses `context.updates`; no UI
module constructs its own service or uses a different repository URL.

## Settings and persistence

Add one setting:

```text
update_check_on_start  bool  true  group "Updates"
```

- Add `GROUP_UPDATES`.
- Add the `SettingSpec` with a clear help string.
- `SettingsService.seed_missing()` populates it for existing databases. No
  schema migration is needed.
- Keep the setting in the Updates tab, not in a second generic tab.

`SettingsPage` builds a custom Updates tab instead of the generic form for this
group. The tab also shows the current version and update controls.

## UI integration

Add a `TAB_UPDATES = "Updates"` path alongside the existing Backup tab.

The Updates tab is a scrollable page containing:

1. A title card with app name, installed version, and data location.
2. A status card with:
   - current status text,
   - latest version and published date,
   - a progress bar hidden when idle,
   - Check now, Download and install, and Open release page buttons.
3. A release notes card using a read-only plain-text widget. Release notes are
   never rendered as rich HTML from GitHub.
4. The automatic-check checkbox.

Avoid a second dialog for checking. The startup prompt is the only modal
notification, and it is not repeated in the same session.

When the startup prompt chooses **Open Updates**, the main window opens Settings
and selects the Updates tab. The Settings page exposes a small public method for
this so MainWindow does not reach into private tab fields.

## Error handling

All update failures are non-fatal and logged under `vardiashift.updates`.

| Situation | User message | Behaviour |
|---|---|---|
| Offline or DNS failure | Could not reach GitHub. Check your internet connection. | Stay on current version |
| GitHub rate limit | GitHub is limiting update checks. Try again later. | Stay on current version |
| Malformed response | The release information could not be read. | Stay on current version |
| No Windows installer asset | This release has no Windows installer. | Offer release page |
| No checksum asset | This release cannot be verified automatically. | Offer release page |
| Checksum mismatch | The download did not match its checksum. Nothing was installed. | Delete partial file |
| Download canceled | Download canceled. | Delete partial file |
| Backup failed | The database backup failed. Continue anyway? | Require explicit choice |
| Installer launch failed | The installer could not be opened. | Keep app open, show path |
| Existing app not packaged | Install is available in the packaged Windows app. | Offer release page |

Errors include no tokens, no stack traces, and no raw GitHub response bodies.

## Release pipeline

Update `.github/workflows/release.yml` in the publish job:

1. Download the build artifacts.
2. Generate one `.sha256` file next to each downloadable artifact, excluding
   existing checksum files.
3. Include those checksum files in the release assets.

The Windows installer checksum asset must be named exactly:

```text
VardiaShift-Setup-Windows-x64.exe.sha256
```

The updater only accepts that name. The Linux checksum is still useful for
manual verification and future Linux support.

## Files expected to change

- `app/services/update_service.py` (new)
- `app/ui/update_worker.py` (new)
- `app/context.py`
- `app/models/settings.py`
- `app/ui/settings.py`
- `app/ui/main_window.py`
- `app/main.py`
- `app/utils/paths.py`
- `app/constants.py` if shared release constants are added
- `.github/workflows/release.yml`
- `tests/test_updates.py` (new)
- `tests/test_update_ui.py` (new or settings test additions)
- `tests/test_settings.py` where the new setting is asserted
- `README.md`
- `CHANGELOG.md`
- `pyproject.toml`
- `installer/windows/VardiaShift.iss`

## Testing

### Service tests

Use a fake opener and temp `AppPaths`. No real network.

- newer stable release returns `UpdateInfo`,
- same version returns `None`,
- older version returns `None`,
- prerelease and draft are rejected,
- malformed tag is rejected,
- exact Windows asset is selected,
- missing installer asset is reported,
- missing checksum blocks installation,
- checksum parse accepts bare and filename forms,
- correct checksum downloads and renames the file,
- bad checksum deletes the partial file,
- cancel deletes the partial file,
- size mismatch deletes the partial file,
- HTTP, timeout, and JSON errors become friendly `UpdateError` messages.

### UI tests

- Updates tab shows current version.
- Check button calls the fake service and shows "up to date".
- Available update shows notes and the install button.
- Download progress updates and does not block the event loop.
- Linux or non-frozen install action opens the release URL instead.
- Startup check respects `update_check_on_start`.
- Startup check shows one prompt and Later suppresses it for the session.
- Closing the page while downloading cancels and cleans up.
- No test performs real HTTP.

### Release tests

- Existing packaging tests keep lazy page modules bundleable.
- The new worker module is imported by Settings, so PyInstaller sees it.
- The release workflow contains checksum generation.
- `python -m compileall -q app tests` and `git diff --check` stay clean.

## Documentation and versioning

- Bump `APP_VERSION`, `pyproject.toml`, and the Inno Setup fallback to `1.8.0`.
- Add a `1.8.0` changelog entry describing the one-time manual install,
  checksum verification, backup before update, and Windows-only installation.
- Update README installation and update instructions.
- Keep README free of em dashes and en dashes.
- State clearly that VardiaShift updates only from this repository and that the
  app remains fully usable offline.

## Acceptance criteria

1. A packaged Windows build shows **Settings > Updates** with the installed
   version.
2. A manual check finds a newer stable GitHub release and shows its notes.
3. The expected Windows installer is downloaded with visible progress.
4. A matching checksum is required before the installer can run.
5. A correct install creates a `pre-update` database backup, launches the normal
   installer, closes VardiaShift cleanly, and leaves attendance data intact.
6. Offline, rate-limited, malformed, unverified, and canceled cases do not
   crash the app and do not run an installer.
7. The automatic check runs at most once per launch, respects the setting, and
   does not block the UI.
8. Linux and development builds can check but cannot replace application files.
9. The next release after 1.8.0 publishes the Windows installer checksum and can
   be installed from inside VardiaShift.
10. The full test suite passes without real network access.

## Rollout

1. Merge and publish `1.8.0`.
2. Existing users install `1.8.0` manually once.
3. Publish the next release with checksums generated by the updated workflow.
4. Verify that a packaged Windows `1.8.0` install can update to that release.
5. Keep the release page and manual installer available as the fallback.
