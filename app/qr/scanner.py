"""QR scanning: webcam, USB keyboard-wedge reader and manual entry.

Three interchangeable input methods feed the same ``scanned`` signal:

1. **Webcam** - OpenCV captures frames and ``QRCodeDetector`` decodes them.
   OpenCV ships with the app, so this works out of the box; the import is
   still guarded so a trimmed install says so plainly instead of failing to
   start.
2. **USB scanner** - Most USB QR readers act as a keyboard and "type" the
   payload followed by Enter.  A Qt event filter captures that burst without
   stealing normal typing, so the kiosk works with no extra hardware config.
3. **Manual entry** - An authorised employee ID typed into a dialog, when the
   settings allow it.

Nothing here touches the database: the widget only emits raw payload text and
lets the attendance service decide what it means.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.ui import theme

OPENCV_AVAILABLE = False
try:  # pragma: no cover - depends on the optional dependency
    import cv2

    OPENCV_AVAILABLE = True
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]

MAX_PAYLOAD_CHARS = 256

#: Reading a frame and copying it into a QImage is cheap. OpenCV's QR
#: detector is not. Refreshing the preview faster than the detector runs
#: keeps the live view smooth while the scan itself stays just as responsive.
PREVIEW_INTERVAL_MS = 80
DETECT_INTERVAL_S = 0.16

#: A USB webcam is rarely guaranteed to be device 0. A built-in camera, a
#: previously unplugged device or a busy handle all shift the numbering, so
#: the scanner probes this many indices before giving up.
MAX_CAMERA_INDEX = 6

#: How long one device gets to produce its first frame before it is treated as
#: absent. Opening a real webcam takes the better part of a second, so this is
#: a ceiling for a camera that is slow to wake - not a delay paid for a device
#: that is simply not there, which fails the ``isOpened`` check at once.
PROBE_TIMEOUT_MS = 3000

#: Gap between frame attempts while waiting for a device to warm up.
FRAME_POLL_S = 0.05

#: How long ``stop()`` waits for a read that may be stuck in the driver. The
#: reader is a daemon thread, so a wedged call cannot keep the process alive;
#: the window still gets control back quickly.
STOP_TIMEOUT_S = 1.0

#: A camera sees the same QR in frame after frame. Remembering the last
#: payload for this long after its last sighting means one presentation emits
#: one scan, while a code taken away and shown again can still be scanned a
#: second time. Two seconds rides out a brief hand shake or a run of missed
#: frames, and is still short enough that the employee does not wait after
#: moving the paper away.
PAYLOAD_RELEASE_S = 2.0

#: Appended to a failed camera start. The camera can be perfectly healthy and
#: still be invisible to one process, so the message points at the two causes
#: an administrator can actually check.
CAMERA_HINT = (
    " If the webcam works in another app, close that app first. On Windows, "
    "allow desktop apps to use the camera in Settings > Privacy & security > "
    "Camera."
)


@dataclass
class ScanCapability:
    webcam: bool
    usb_scanner: bool
    manual: bool

    @property
    def any_method(self) -> bool:
        return self.webcam or self.usb_scanner or self.manual

    def summary(self) -> str:
        methods = []
        if self.webcam:
            methods.append("Webcam")
        if self.usb_scanner:
            methods.append("USB scanner")
        if self.manual:
            methods.append("Manual entry")
        return "  •  ".join(methods) if methods else "No input method available"


def capability(manual_allowed: bool = True) -> ScanCapability:
    return ScanCapability(
        webcam=OPENCV_AVAILABLE,
        usb_scanner=True,   # always: it is just keyboard input
        manual=manual_allowed,
    )


def _release(capture) -> None:
    try:
        capture.release()
    except Exception:  # pragma: no cover - defensive
        pass


def _video_backends(platform: str | None = None) -> tuple[int | None, ...]:
    """Camera backends to try, in the order most likely to see a webcam.

    OpenCV picks Media Foundation by default on Windows. That works for many
    cameras, but a fair number of USB webcams open there and never deliver a
    frame, while the older DirectShow path sees them immediately. Trying both
    is what turns "No camera detected" into a working preview without asking
    the administrator to change a system setting.

    On Linux and macOS the platform native backend is the only useful one, so
    the list has a single entry. A build with no constants at all falls back
    to OpenCV's own choice, exactly as the app behaved before.
    """
    if not OPENCV_AVAILABLE:
        return ()
    platform = sys.platform if platform is None else platform
    names: tuple[str, ...]
    if platform.startswith("win"):
        names = ("CAP_DSHOW", "CAP_MSMF")
    elif platform == "darwin":
        names = ("CAP_AVFOUNDATION",)
    elif platform.startswith("linux"):
        names = ("CAP_V4L2",)
    else:
        names = ()

    backends: list[int | None] = []
    for name in names:
        value = getattr(cv2, name, None)
        if value is not None and value not in backends:
            backends.append(value)
    # A backend-less build still gets one honest attempt through CAP_ANY.
    return tuple(backends) if backends else (None,)


def _make_capture(index: int, backend: int | None = None):
    """Construct a capture handle for one index, using a named backend.

    Deliberately does not pass ``CAP_PROP_OPEN_TIMEOUT_MSEC``. It looks like
    the obvious way to bound a slow device, but handing it to
    ``VideoCapture()`` makes the V4L2/FFMPEG path reject the open outright -
    measured on 5.0.0, a perfectly present camera reports "not opened" and the
    app answers "No camera found". The frame wait in ``_wait_for_frame`` is
    what bounds a slow device instead.
    """
    if not OPENCV_AVAILABLE:
        return None
    try:
        if backend is None:
            return cv2.VideoCapture(index)
        return cv2.VideoCapture(index, backend)
    except Exception:  # pragma: no cover - depends on the OpenCV build
        return None


def _wait_for_frame(capture, timeout_ms: int) -> bool:
    """Read until one frame arrives, or the device runs out of time."""
    for prop, value in (
        (cv2.CAP_PROP_FRAME_WIDTH, 640),
        (cv2.CAP_PROP_FRAME_HEIGHT, 480),
    ):
        try:
            capture.set(prop, value)
        except Exception:  # pragma: no cover - defensive
            pass

    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    while True:
        try:
            ok, frame = capture.read()
        except Exception:
            ok, frame = False, None
        if ok and frame is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(FRAME_POLL_S)


def _open_capture(
    index: int,
    timeout_ms: int = PROBE_TIMEOUT_MS,
    backends: tuple[int | None, ...] | None = None,
):
    """Open one capture handle, and hand it back only once it has sent a frame.

    OpenCV reports success for an index with nothing behind it on some
    backends, and a handle that opens but never delivers a frame is useless:
    the kiosk would offer that device, try to start it, and die a second later
    with "the camera stopped sending frames". A frame read is the only honest
    test, so this waits for one up to ``timeout_ms`` and gives the handle back
    if none arrives.

    ``backends`` is normally left alone so every backend for this platform is
    tried. The discovery loop passes one backend at a time so it can sweep
    every index with the most compatible backend before paying for a second
    pass.
    """
    if backends is None:
        backends = _video_backends()
    for backend in backends:
        capture = _make_capture(index, backend)
        if capture is None:
            continue
        try:
            opened = bool(capture.isOpened())
        except Exception:  # pragma: no cover - depends on the OpenCV build
            opened = False
        if opened and _wait_for_frame(capture, timeout_ms):
            return capture
        _release(capture)
    return None


def list_cameras(
    max_index: int = MAX_CAMERA_INDEX,
    timeout_ms: int = PROBE_TIMEOUT_MS,
    should_stop=None,
) -> list[int]:
    """Every video index that currently answers with a frame.

    Used to fill the kiosk's camera picker, so the admin can choose the webcam
    instead of hoping the app guessed it. Probing opens each candidate device,
    so this takes a second or more per connected camera - callers on the GUI
    thread should run it in the background.

    The sweep is backend-major: every index is tried with DirectShow (on
    Windows) before the fallback backend gets its own sweep. Both sweeps run,
    because a built-in camera can answer on the first backend while the USB
    webcam only appears on the second. The results are merged by index.

    ``should_stop`` is polled between devices, so a window that is closing can
    cut a long probe short instead of waiting it out.
    """
    limit = max(0, int(max_index))
    found: set[int] = set()
    for backend in _video_backends():
        for index in range(limit):
            if should_stop is not None and should_stop():
                return sorted(found)
            capture = _open_capture(index, timeout_ms, (backend,))
            if capture is None:
                continue
            _release(capture)
            found.add(index)
    # Both backends are swept on purpose. A built-in camera can answer on the
    # first backend while a USB webcam only appears on the second, and
    # stopping after the first hit would hide the camera the admin plugged in.
    return sorted(found)


class CameraScanner(QObject):
    """Background webcam reader that pushes decoded payloads to a signal."""

    frame_ready = Signal(QImage)
    decoded = Signal(str)
    camera_error = Signal(str)

    # Consecutive bad frames before the camera is declared dead (~1 second).
    FAILURE_THRESHOLD = 8

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._capture = None
        self._detector = None
        self._camera_index: int | None = None
        self._reader: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._stop_event.set()
        self._failures = 0
        self._error_reported = False
        #: The payload most recently seen in the frame, and when it was last
        #: seen. Used to keep one held QR from firing the kiosk repeatedly.
        self._last_payload: str | None = None
        self._payload_seen_at = 0.0
        #: When the detector last ran, so preview frames can arrive more often
        #: than QR decodes.
        self._last_detect_at = 0.0

    @property
    def available(self) -> bool:
        return OPENCV_AVAILABLE

    @property
    def camera_index(self) -> int | None:
        """The index actually in use, or ``None`` when no camera is running."""
        return self._camera_index

    def start(
        self,
        camera_index: int | None = None,
        max_index: int = MAX_CAMERA_INDEX,
    ) -> tuple[bool, str]:
        """Open a camera, probing several indices unless one is named.

        ``camera_index=None`` means auto-detect: try every index up to
        ``max_index`` and take the first that opens. A named index is honoured
        exactly, because being unable to start the camera the admin picked has
        to be visible rather than silently "helpfully" substituted.
        """
        if not OPENCV_AVAILABLE:
            return False, "Webcam scanning needs the optional 'opencv-python' package."
        if self.running:
            return False, "The camera is already running."

        # A previous attempt may have timed out while releasing a wedged
        # device. Clear that state before opening anything new.
        self.stop()

        if camera_index is None:
            candidates = list(range(max(0, int(max_index))))
        else:
            candidates = [int(camera_index)]

        # Backend-major: a Windows camera that DirectShow can see is found on
        # the first pass, without opening every index twice. If that pass sees
        # nothing, Media Foundation gets its own full sweep.
        for backend in _video_backends():
            for index in candidates:
                capture = _open_capture(index, backends=(backend,))
                if capture is None:
                    continue
                try:
                    self._capture = capture
                    self._detector = cv2.QRCodeDetector()
                    self._camera_index = index
                    self._failures = 0
                    self._error_reported = False
                    self._last_payload = None
                    self._payload_seen_at = 0.0
                    self._last_detect_at = 0.0
                    self._stop_event.clear()
                    self._reader = threading.Thread(
                        target=self._read_loop,
                        name="VardiaShiftCamera",
                        daemon=True,
                    )
                    self._reader.start()
                    return True, f"Camera {index} started."
                except Exception as exc:  # pragma: no cover - hardware dependent
                    _release(capture)
                    self._capture = None
                    return False, f"Could not start the camera: {exc}"

        if camera_index is None:
            return False, (
                "No camera found. Tried video devices "
                f"0 to {max(0, int(max_index)) - 1}. Connect a webcam, or pick "
                f"one from the camera list.{CAMERA_HINT}"
            )
        return False, (
            f"Camera {camera_index} could not be opened. Pick another from the "
            f"camera list, or reconnect the device.{CAMERA_HINT}"
        )

    def stop(self) -> None:
        """Stop reading and release the device without freezing the window."""
        self._stop_event.set()
        reader, self._reader = self._reader, None
        if reader is not None and reader is not threading.current_thread():
            # A driver read can block when the camera is unplugged. Waiting
            # forever here would freeze the kiosk, so the wait is short and
            # the reader is a daemon thread that cannot outlive the process.
            reader.join(STOP_TIMEOUT_S)
        capture, self._capture = self._capture, None
        self._camera_index = None
        self._detector = None
        self._failures = 0
        self._last_payload = None
        self._payload_seen_at = 0.0
        self._last_detect_at = 0.0
        if capture is not None:
            _release(capture)

    @property
    def running(self) -> bool:
        if self._capture is None or self._stop_event.is_set():
            return False
        reader = self._reader
        return reader is None or reader.is_alive()

    def _read_loop(self) -> None:
        """Read and decode on a worker thread, never on the UI thread.

        ``capture.read()`` blocks until the driver answers, and QR decoding
        costs a measurable slice of the CPU. Doing either on the GUI thread
        made the kiosk stutter while the camera ran and froze it outright
        when a camera was unplugged mid-frame.
        """
        while not self._stop_event.is_set():
            now = time.monotonic()
            detect = now - self._last_detect_at >= DETECT_INTERVAL_S
            if detect:
                self._last_detect_at = now
            self._grab(detect=detect)
            if self._stop_event.is_set():
                break
            self._stop_event.wait(max(0.0, PREVIEW_INTERVAL_MS / 1000.0))

    def _grab(self, detect: bool = True) -> None:
        capture = self._capture
        if capture is None:
            return
        try:
            ok, frame = capture.read()
        except Exception:
            ok, frame = False, None
        # A stop can land while the driver is answering. Do not emit a frame
        # or start a new failure count after the caller has moved on.
        if self._stop_event.is_set():
            return
        if not ok or frame is None:
            self._note_failure("The camera stopped sending frames.")
            return

        detector = self._detector
        if detector is None:
            return
        try:
            height, width, channels = frame.shape
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            image = QImage(rgb.data, width, height, 3 * width, QImage.Format.Format_RGB888)
            self.frame_ready.emit(image.copy())
        except Exception as exc:
            self._note_failure(f"The camera feed could not be read ({exc}).")
            return
        self._failures = 0
        if not detect:
            return
        try:
            payload, points, _ = detector.detectAndDecode(frame)
        except Exception as exc:
            self._note_failure(f"The camera feed could not be read ({exc}).")
            return
        self._emit_payload_once(payload)

    def _emit_payload_once(self, payload: str | None) -> None:
        """Emit a decoded payload once while it stays in front of the camera.

        A camera decodes the same QR on every frame. Emitting each frame made
        the kiosk reset a finished result and process the same code again
        before the employee could lower the paper. Remembering the last
        payload fixes that; an empty frame for ``PAYLOAD_RELEASE_S`` clears
        the memory, so the same code can be scanned again for a later action.
        """
        text = (payload or "").strip()
        now = time.monotonic()
        if not text:
            if (
                self._last_payload is not None
                and now - self._payload_seen_at >= PAYLOAD_RELEASE_S
            ):
                self._last_payload = None
            return
        if text != self._last_payload:
            self._last_payload = text
            self._payload_seen_at = now
            self.decoded.emit(text)
            return
        self._payload_seen_at = now

    def _note_failure(self, message: str) -> None:
        self._failures += 1
        if self._failures >= self.FAILURE_THRESHOLD and not self._error_reported:
            self._error_reported = True
            # Stop the reader without joining it: this can run on the reader
            # thread itself, and joining there would deadlock.
            self._stop_event.set()
            capture, self._capture = self._capture, None
            self._camera_index = None
            if capture is not None:
                _release(capture)
            self.camera_error.emit(f"{message} The camera was stopped.")


class KeyboardWedgeFilter(QObject):
    """Captures fast keyboard bursts that end with Enter (USB QR readers)."""

    def __init__(self, on_payload, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._on_payload = on_payload
        self._buffer: list[str] = []
        self._last_key_at = 0.0

    def reset(self) -> None:
        self._buffer.clear()

    def handle_key(self, text: str, has_event: bool) -> bool:
        """Feed one key press.  Returns ``True`` when it was consumed."""
        now = time.monotonic()
        if now - self._last_key_at > 0.35:
            self._buffer.clear()
        self._last_key_at = now

        if text in ("\r", "\n"):
            payload = "".join(self._buffer).strip()
            self._buffer.clear()
            if len(payload) >= 8 and len(payload) <= MAX_PAYLOAD_CHARS and not payload.isspace():
                self._on_payload(payload)
                return True
            return False

        if text and text.isprintable():
            if len(self._buffer) < MAX_PAYLOAD_CHARS:
                self._buffer.append(text)
        return False


class ScannerWidget(QWidget):
    """Combined scanning panel with a live camera preview."""

    scanned = Signal(str)
    manual_requested = Signal()

    def __init__(
        self,
        manual_allowed: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._camera = CameraScanner(self)
        self._wedge = KeyboardWedgeFilter(self._on_wedge_payload)
        self._manual_allowed = manual_allowed
        self._cooldown_until = 0.0

        self._camera.frame_ready.connect(self._show_frame)
        self._camera.decoded.connect(self._on_camera_payload)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self._preview = QLabel("Camera preview appears here")
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview.setMinimumHeight(190)
        self._preview.setStyleSheet(
            f"background: {theme.BG}; color: {theme.TEXT_SOFT}; border-radius: 10px;"
            f"border: 1px dashed {theme.BORDER_STRONG}; font-size: 12px;"
        )
        layout.addWidget(self._preview)

        controls = QHBoxLayout()
        controls.setSpacing(8)

        self._camera_button = QPushButton("Start camera")
        self._camera_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._camera_button.clicked.connect(self.toggle_camera)
        self._camera_button.setEnabled(OPENCV_AVAILABLE)
        if not OPENCV_AVAILABLE:
            self._camera_button.setToolTip(
                "Install the optional 'opencv-python' package to enable webcam scanning."
            )
        controls.addWidget(self._camera_button)

        if manual_allowed:
            self._manual_button = QPushButton("Enter ID manually")
            self._manual_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._manual_button.clicked.connect(self.manual_requested.emit)
            controls.addWidget(self._manual_button)

        controls.addStretch(1)
        layout.addLayout(controls)

        self._status = QLabel("")
        self._status.setProperty("role", "hint")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        self._manual_row: QWidget | None = None

    # -- properties ----------------------------------------------------------
    @property
    def camera_running(self) -> bool:
        return self._camera.running

    # -- camera --------------------------------------------------------------
    def toggle_camera(self) -> None:
        if self._camera.running:
            self.stop_camera()
        else:
            ok, message = self._camera.start()
            self._set_status(message, error=not ok)
            self._camera_button.setText("Stop camera" if ok else "Start camera")

    def start_camera(self) -> tuple[bool, str]:
        if self._camera.running:
            return True, "Camera already running."
        return self._camera.start()

    def stop_camera(self) -> None:
        self._camera.stop()
        self._camera_button.setText("Start camera")
        self._preview.setText("Camera preview appears here")
        self._preview.setPixmap(QPixmap())

    def _show_frame(self, image: QImage) -> None:  # pragma: no cover - needs camera
        pixmap = QPixmap.fromImage(image).scaled(
            self._preview.width() - 4,
            self._preview.height() - 4,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._preview.setPixmap(pixmap)

    def _on_camera_payload(self, payload: str) -> None:  # pragma: no cover
        self.emit_scanned(payload)

    # -- keyboard wedge ------------------------------------------------------
    def handle_key(self, text: str) -> bool:
        return self._wedge.handle_key(text, True)

    def _on_wedge_payload(self, payload: str) -> None:
        self.emit_scanned(payload)

    # -- public entry points -------------------------------------------------
    def emit_scanned(self, payload: str) -> None:
        """Emit a payload, honouring a short de-duplication cooldown."""
        text = (payload or "").strip()
        if not text:
            return
        now = time.monotonic()
        if now < self._cooldown_until:
            return
        self._cooldown_until = now + 1.0
        self.scanned.emit(text)

    def set_status(self, message: str, error: bool = False) -> None:
        self._set_status(message, error)

    def _set_status(self, message: str, error: bool = False) -> None:
        self._status.setText(message)
        self._status.setProperty("role", "error" if error else "hint")
        self._status.style().unpolish(self._status)
        self._status.style().polish(self._status)

    def close(self) -> bool:  # pragma: no cover - Qt lifecycle
        self._camera.stop()
        return super().close()


class ManualEntryDialog(QWidget):
    """Fallback dialog for typing an employee ID instead of scanning."""

    def __init__(
        self,
        employees,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        from PySide6.QtWidgets import QDialog, QDialogButtonBox

        self._dialog = QDialog(self)
        self._dialog.setWindowTitle("Enter employee ID")
        self._dialog.setMinimumWidth(440)

        layout = QVBoxLayout(self._dialog)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)

        heading = QLabel("Manual clock-in")
        heading.setStyleSheet(f"font-size: 15px; font-weight: 700; color: {theme.TEXT};")
        layout.addWidget(heading)

        note = QLabel(
            "Use this only when a scanner is unavailable. The entry is recorded "
            "as a manual correction in the attendance history."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px;")
        layout.addWidget(note)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Employee ID or name")
        self._search.textChanged.connect(self._filter)
        layout.addWidget(self._search)

        from PySide6.QtWidgets import QListWidget, QListWidgetItem

        self._list = QListWidget()
        self._list.itemDoubleClicked.connect(lambda _: self._accept())
        layout.addWidget(self._list)

        self._employees = list(employees)
        self._populate(self._employees)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.accepted.connect(self._accept)
        self._buttons.rejected.connect(self._dialog.reject)
        layout.addWidget(self._buttons)

    def _populate(self, employees) -> None:
        from PySide6.QtWidgets import QListWidgetItem

        self._list.clear()
        for employee in employees:
            label = f"{employee.employee_code}   {employee.full_name}"
            if employee.badge_code:
                label += f"   [{employee.badge_code}]"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, employee.employee_id)
            self._list.addItem(item)
        if self._list.count():
            self._list.setCurrentRow(0)

    def _filter(self, text: str) -> None:
        needle = (text or "").strip().lower()
        if not needle:
            self._populate(self._employees)
            return
        matches = [
            employee
            for employee in self._employees
            if needle in employee.full_name.lower()
            or needle in employee.employee_code.lower()
            or needle in (employee.department or "").lower()
            or needle in (employee.badge_code or "").lower()
        ]
        self._populate(matches)

    def _accept(self) -> None:
        item = self._list.currentItem()
        if item is None:
            return
        employee_id = item.data(Qt.ItemDataRole.UserRole)
        from app.models.employee import Employee

        for employee in self._employees:
            if employee.employee_id == employee_id:
                self.selected_employee = employee
                break
        self._dialog.accept()

    selected_employee: Employee | None = None

    def exec(self) -> int:
        return self._dialog.exec()

    def show(self) -> None:
        self._dialog.show()


__all__ = [
    "CameraScanner",
    "ManualEntryDialog",
    "OPENCV_AVAILABLE",
    "ScanCapability",
    "ScannerWidget",
    "capability",
    "list_cameras",
]