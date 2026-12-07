"""Core attendance business rules: time in, time out, corrections, progress."""

from __future__ import annotations

import sqlite3
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

from app.constants import QR_TIME_IN, QR_TIME_OUT
from app.database.repositories import Repositories, token_fingerprint
from app.models.attendance import (
    ATTENDANCE_CLOSED,
    ATTENDANCE_MISSING,
    ATTENDANCE_OPEN,
    AttendanceDay,
    AttendanceRecord,
    AttendanceStatus,
    ClockResult,
    DailyBreakdown,
    EmployeeToday,
    WeekProgress,
)
from app.models.audit import (
    ACTION_ATTENDANCE_CORRECT,
    ACTION_AUTO_CLOSE,
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
)
from app.models.employee import Employee, EmployeeStatus
from app.models.leave import leave_label
from app.models.shift import Shift, scheduled_window
from app.services.settings_service import SettingsService
from app.utils.time_utils import TimeUtils, WorkWeek

# Error codes surfaced to the UI ---------------------------------------------
ERR_ALREADY_TIMED_IN = "already_timed_in"
ERR_ALREADY_TIMED_OUT = "already_timed_out"
ERR_NOT_TIMED_IN = "not_timed_in"
ERR_INACTIVE = "inactive"
ERR_UNKNOWN_EMPLOYEE = "unknown_employee"
ERR_DUPLICATE = "duplicate_scan"
ERR_INVALID_TIME = "invalid_time"
ERR_SESSION_CONFLICT = "session_conflict"

VALID_SOURCES = ("qr", "manual", "auto", "correction", "phone")
SOURCE_LABELS = {
    "qr": "Desktop",
    "manual": "Desktop",
    "auto": "Auto time-out",
    "correction": "Admin correction",
    "phone": "Phone",
}

# Note on timestamps: every untrusted entry point (kiosk scans, USB wedge
# input, phone check-ins) stamps with the server's own clock at handling
# time, so a client with a wrong clock cannot inject future times.
# Explicit moments only come from deliberate admin corrections, which are
# audit-trailed.


class ClockError(Exception):
    """A clock attempt that must be rejected, with a friendly message."""

    def __init__(self, message: str, code: str, title: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.title = title


class ClockOutcome:
    """Alias kept for readability at call sites."""


@dataclass
class ScheduleMetrics:
    """Per-block lateness, early-out and uncovered scheduled time."""

    late_minutes: int = 0
    early_minutes: int = 0
    missing_minutes: int = 0
    absent_blocks: int = 0
    block_count: int = 0
    has_sessions: bool = False
    issues: list[str] = field(default_factory=list)


@dataclass
class DashboardSummary:
    active_employees: int = 0
    inactive_employees: int = 0
    currently_working: int = 0
    timed_out: int = 0
    missing_time_out: int = 0
    not_in: int = 0
    today_minutes: int = 0
    week_minutes: int = 0
    week_goal_minutes: int = 0
    rows: list[EmployeeToday] = field(default_factory=list)
    week_label: str = ""

    @property
    def week_percent(self) -> float:
        if not self.week_goal_minutes:
            return 0.0
        return min(999.0, round(self.week_minutes / self.week_goal_minutes * 100.0, 1))

    @property
    def today_text(self) -> str:
        return TimeUtils.format_duration(self.today_minutes)

    @property
    def week_text(self) -> str:
        return TimeUtils.format_duration(self.week_minutes)

    @property
    def goal_text(self) -> str:
        return TimeUtils.format_duration(self.week_goal_minutes)


class AttendanceService:
    def __init__(
        self,
        repos: Repositories,
        settings: SettingsService,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self.repos = repos
        self.settings = settings
        # Injectable clock.  Production uses the configured time zone; tests and a
        # future cloud-sync layer can freeze or advance "now" deterministically.
        self._now_provider = now_provider
        # One reentrant lock per employee serialises concurrent clock attempts
        # for the same person (kiosk + phone at once). Different employees
        # never block each other. The UNIQUE(employee_id, work_date)
        # constraint remains as the final backstop.
        self._clock_locks: dict[int, threading.RLock] = defaultdict(threading.RLock)
        self._locks_guard = threading.Lock()

    def set_now_provider(self, provider: Callable[[], datetime] | None) -> None:
        self._now_provider = provider

    def _lock_for(self, employee_id: int) -> threading.RLock:
        with self._locks_guard:
            return self._clock_locks[employee_id]

    @staticmethod
    def check_source(source: str) -> str:
        """Normalise an attendance source, rejecting anything unknown."""
        if source in VALID_SOURCES:
            return source
        raise ClockError(
            f"Unknown attendance source: {source!r}.",
            ERR_INVALID_TIME,
            "Cannot record",
        )

    @staticmethod
    def source_label(source: str) -> str:
        return SOURCE_LABELS.get(source, source.replace("_", " ").title())

    def resolve_auto_kind(self, employee: Employee) -> str:
        """Which action a single scan means: out when working, in otherwise."""
        status = self.current_status(employee)
        if status in (ATTENDANCE_OPEN, ATTENDANCE_MISSING):
            return QR_TIME_OUT
        return QR_TIME_IN

    # -- convenience ---------------------------------------------------------
    @property
    def clock(self) -> TimeUtils:
        return self.settings.time_utils()

    def now(self) -> datetime:
        if self._now_provider is not None:
            return self._now_provider()
        return self.clock.now()

    def today(self) -> date:
        return self.now().date()

    def _today_str(self, moment: datetime | None = None) -> str:
        return (moment or self.now()).strftime("%Y-%m-%d")

    def goal_minutes(self, employee: Employee) -> int:
        return self.settings.goal_minutes_for(employee.weekly_goal_hours)

    # -- validation helpers --------------------------------------------------
    def _ensure_clockable(self, employee: Employee) -> Employee:
        """Re-read the employee so a stale object cannot bypass a deactivation."""
        current = self.repos.employees.get(employee.employee_id)
        if current is None:
            raise ClockError(
                "That employee record no longer exists.", ERR_UNKNOWN_EMPLOYEE, "Unknown Employee"
            )
        if current.status != EmployeeStatus.ACTIVE:
            raise ClockError(
                f"{current.full_name} is inactive and cannot record attendance. "
                "Ask an administrator to reactivate the account.",
                ERR_INACTIVE,
                "Account Inactive",
            )
        return current

    def _reject_duplicate_scan(
        self,
        payload_text: str,
        kind: str,
        moment: datetime | None = None,
        employee_id: int | None = None,
    ) -> None:
        """Ignore the *same employee* re-scanning the same code seconds later.

        Scoped by employee so that several people queueing at the shared
        Time In code are never blocked by one another.
        """
        window = self.settings.settings.duplicate_scan_window_seconds
        if window <= 0:
            return
        last = self.repos.attendance.last_scan_event(token_fingerprint(payload_text), employee_id)
        if not last:
            return
        work_date = (moment or self.now()).strftime("%Y-%m-%d")
        if last["work_date"] and last["work_date"] != work_date:
            return  # a legitimate scan on a different day, not a duplicate

        # scan_events.created_at is stored in UTC, so the comparison must be
        # timezone-aware too - comparing against naive local time would skew the
        # window by the machine's UTC offset.
        try:
            previous = datetime.fromisoformat(str(last["created_at"]))
        except ValueError:
            return
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - previous).total_seconds()
        if age < window:
            raise ClockError(
                f"This QR code was just scanned {int(max(1, window - age))} second(s) ago. "
                "Nothing was recorded twice.",
                ERR_DUPLICATE,
                "Duplicate Scan Ignored",
            )

    def _log_scan(
        self,
        payload: str,
        kind: str,
        employee_id: int | None,
        accepted: bool,
        result: str,
        work_date: str = "",
    ) -> None:
        try:
            self.repos.attendance.record_scan_event(
                token_fingerprint(payload),
                kind,
                employee_id,
                payload[:64],
                accepted,
                result,
                work_date,
            )
        except Exception:  # pragma: no cover - scanning must never hard-fail
            pass

    # -- time in -------------------------------------------------------------
    def time_in(
        self,
        employee: Employee,
        moment: datetime | None = None,
        source: str = "qr",
        note: str = "",
    ) -> ClockResult:
        moment = moment or self.now()
        source = self.check_source(source)
        work_date = moment.strftime("%Y-%m-%d")
        employee = self._ensure_clockable(employee)

        existing = self.repos.attendance.get_for_date(employee.employee_id, work_date)
        if existing is not None and existing.is_open:
            open_session = self.repos.attendance.open_session_for(
                employee.employee_id, work_date
            )
            raise ClockError(
                f"{employee.full_name} is already clocked in. Time In: "
                f"{self.clock.format_time(open_session.time_in if open_session else existing.time_in)}.",
                ERR_ALREADY_TIMED_IN,
                "Already Timed In",
            )

        # Guard against an open session left behind from a previous day.
        stale = [
            record
            for record in self.repos.attendance.open_sessions()
            if record.employee_id == employee.employee_id
        ]
        if stale:
            record = stale[0]
            raise ClockError(
                f"{employee.full_name} has an unfinished session from "
                f"{self.clock.format_date(record.work_date)} "
                f"(Time In {self.clock.format_time(record.time_in)}). "
                "An administrator must close it before a new session can start.",
                ERR_SESSION_CONFLICT,
                "Unfinished Session",
            )

        flag_note = self._early_flag_note(moment)
        combined_note = " • ".join(part for part in (flag_note, note) if part)

        try:
            attendance_id = self.repos.attendance.open_session(
                employee_id=employee.employee_id,
                work_date=work_date,
                time_in=TimeUtils.to_iso(moment),
                source=source,
                note=combined_note,
            )
        except sqlite3.IntegrityError as exc:
            # The partial unique index allows only one open session per
            # employee. A concurrent request won that race; re-read and report
            # the real state instead of leaking a database error.
            raced = self.repos.attendance.open_session_for(employee.employee_id)
            if raced is not None:
                if raced.work_date == work_date:
                    raise ClockError(
                        f"{employee.full_name} is already clocked in. Time In: "
                        f"{self.clock.format_time(raced.time_in)}.",
                        ERR_ALREADY_TIMED_IN,
                        "Already Timed In",
                    ) from exc
                raise ClockError(
                    f"{employee.full_name} has an unfinished session from "
                    f"{self.clock.format_date(raced.work_date)} "
                    f"(Time In {self.clock.format_time(raced.time_in)}). "
                    "An administrator must close it before a new session can "
                    "start.",
                    ERR_SESSION_CONFLICT,
                    "Unfinished Session",
                ) from exc
            raise
        week = self.week_progress(employee, self.clock.week_bounds())
        return ClockResult(
            success=True,
            kind=QR_TIME_IN,
            attendance_id=attendance_id,
            employee_code=employee.employee_code,
            full_name=employee.full_name,
            department=employee.department,
            position=employee.position,
            timestamp=moment,
            session_minutes=0,
            message="Have a productive day!",
            weekly_minutes=week.worked_minutes,
            weekly_goal_minutes=week.goal_minutes,
        )

    def _early_flag_note(self, moment: datetime) -> str:
        allowance = self.settings.settings.early_in_allowance_minutes
        if allowance <= 0:
            return ""
        try:
            shift_start = self.clock.parse_time_of_day(self.settings.settings.shift_start)
        except ValueError:
            return ""
        boundary = (moment.replace(hour=shift_start.hour, minute=shift_start.minute, second=0)
                    - timedelta(minutes=allowance))
        if moment < boundary:
            return f"Early time-in (before {self.clock.format_time(boundary)})"
        return ""

    # -- time out ------------------------------------------------------------
    def time_out(
        self,
        employee: Employee,
        moment: datetime | None = None,
        source: str = "qr",
        note: str = "",
    ) -> ClockResult:
        moment = moment or self.now()
        source = self.check_source(source)
        work_date = moment.strftime("%Y-%m-%d")
        employee = self._ensure_clockable(employee)

        record = self.repos.attendance.open_session_for(employee.employee_id, work_date)
        if record is None:
            # A forgotten session from an earlier day may still be open.
            record = self.repos.attendance.open_session_for(employee.employee_id)
        if record is None:
            day = self.repos.attendance.get_for_date(employee.employee_id, work_date)
            if day is not None and day.time_out is not None:
                raise ClockError(
                    f"{employee.full_name} already clocked out at "
                    f"{self.clock.format_time(day.time_out)} "
                    f"(worked {self.clock.format_duration(day.duration_minutes)}).",
                    ERR_ALREADY_TIMED_OUT,
                    "Already Timed Out",
                )
            raise ClockError(
                f"{employee.full_name} has not clocked in yet today. "
                "Scan the employee QR, then the Time In QR.",
                ERR_NOT_TIMED_IN,
                "Not Timed In",
            )
        work_date = record.work_date

        minutes = TimeUtils.duration_minutes(record.time_in, moment)
        self.repos.attendance.close_session(
            record.attendance_id, TimeUtils.to_iso(moment), minutes, note, source
        )
        day = self.repos.attendance.get_for_date(employee.employee_id, work_date)
        week = self.week_progress(employee, self.clock.week_bounds())
        return ClockResult(
            success=True,
            kind=QR_TIME_OUT,
            attendance_id=record.attendance_id,
            employee_code=employee.employee_code,
            full_name=employee.full_name,
            department=employee.department,
            position=employee.position,
            timestamp=moment,
            previous_time_in=TimeUtils.parse(record.time_in),
            session_minutes=minutes,
            day_minutes=(day.duration_minutes or 0) if day else minutes,
            message="Today's work time",
            weekly_minutes=week.worked_minutes,
            weekly_goal_minutes=week.goal_minutes,
        )

    # -- scan-driven entry points -------------------------------------------
    def record_scan(
        self,
        employee: Employee,
        action_kind: str,
        payload_text: str,
        moment: datetime | None = None,
        source: str = "qr",
    ) -> ClockResult:
        """Validate duplicate scans then perform the requested clock action.

        The whole operation holds the employee's clock lock, so a kiosk scan
        and a phone request arriving at the same instant cannot interleave.
        """
        kind = action_kind or ""
        moment = moment or self.now()
        source = self.check_source(source)
        work_date = moment.strftime("%Y-%m-%d")
        with self._lock_for(employee.employee_id):
            self._reject_duplicate_scan(payload_text, kind, moment, employee.employee_id)

            # Housekeeping while the app is in use: yesterday's forgotten
            # sessions close the next time anyone scans, so the new scan
            # lands on clean data. Never fires when the rule is off.
            try:
                self.auto_close_missing_timeouts(moment)
            except Exception:  # pragma: no cover - scanning must not stall
                pass

            if kind == QR_TIME_IN:
                result = self.time_in(employee, moment, source=source)
            elif kind == QR_TIME_OUT:
                result = self.time_out(employee, moment, source=source)
            else:
                raise ClockError("Unknown action code.", ERR_INVALID_TIME, "Unknown QR Code")

            self._log_scan(payload_text, kind, employee.employee_id, True, result.kind, work_date)
            return result

    def record_auto_scan(
        self,
        employee: Employee,
        payload_text: str,
        moment: datetime | None = None,
        source: str = "qr",
    ) -> ClockResult:
        """Single-scan clocking: out when working, in otherwise."""
        moment = moment or self.now()
        with self._lock_for(employee.employee_id):
            kind = self.resolve_auto_kind(employee)
            return self.record_scan(employee, kind, payload_text, moment, source)

    def note_failed_scan(self, payload_text: str, kind: str, reason: str) -> None:
        self._log_scan(payload_text, kind, None, False, reason[:160], self.today().isoformat())

    # -- status queries ------------------------------------------------------
    def record_for_today(
        self, employee: Employee, moment: datetime | None = None
    ) -> AttendanceDay | None:
        return self.repos.attendance.get_for_date(
            employee.employee_id, self._today_str(moment)
        )

    def current_status(self, employee: Employee, moment: datetime | None = None) -> str:
        record = self.record_for_today(employee, moment)
        if record is None:
            return AttendanceStatus.NOT_IN
        return record.status

    def status_lines(self, employee: Employee) -> list[str]:
        """Multi-line description used by the kiosk result panel."""
        clock = self.clock
        record = self.record_for_today(employee)
        lines: list[str] = []
        if record is None:
            lines.append("No attendance recorded yet today.")
            return lines
        if record.time_in:
            lines.append(f"Time In: {clock.format_time(record.time_in)}")
        if record.time_out:
            lines.append(f"Time Out: {clock.format_time(record.time_out)}")
        if record.session_count > 1:
            lines.append(f"Sessions today: {record.session_count}")
        if record.is_open and record.open_since:
            elapsed = TimeUtils.elapsed_minutes(
                TimeUtils.parse(record.open_since) or self.now(), self.now()
            )
            lines.append(f"Working for: {clock.format_duration(elapsed)}")
        if record.sessions:
            lines.append(
                f"Today's Work Time: {clock.format_duration(record.minutes_at(self.now()))}"
            )
        return lines

    # -- aggregates ----------------------------------------------------------
    def daily_minutes(self, employee_id: int, day: date) -> int:
        return self.repos.attendance.minutes_for_employee(
            employee_id, day.strftime("%Y-%m-%d"), day.strftime("%Y-%m-%d"), TimeUtils.to_iso(self.now())
        )

    def week_minutes(self, employee_id: int, window: WorkWeek | None = None) -> int:
        window = window or self.clock.week_bounds()
        return self.repos.attendance.minutes_for_employee(
            employee_id,
            window.start.strftime("%Y-%m-%d"),
            window.end.strftime("%Y-%m-%d"),
            TimeUtils.to_iso(self.now()),
        )

    def week_progress(self, employee: Employee, window: WorkWeek | None = None) -> WeekProgress:
        clock = self.clock
        window = window or clock.week_bounds()
        start = window.start.strftime("%Y-%m-%d")
        end = window.end.strftime("%Y-%m-%d")
        worked = self.repos.attendance.minutes_for_employee(
            employee.employee_id, start, end, TimeUtils.to_iso(self.now())
        )
        daily_totals = self.repos.attendance.daily_totals(employee.employee_id, start, end)
        now = self.now()
        today_str = now.strftime("%Y-%m-%d")

        days: list[DailyBreakdown] = []
        for day in clock.date_range(window.start, window.end):
            key = day.strftime("%Y-%m-%d")
            totals = daily_totals.get(key)
            minutes = 0
            sessions = 0
            status = AttendanceStatus.NOT_IN
            first_in = last_out = None
            if totals:
                sessions = int(totals["sessions"])
                minutes = int(totals["minutes"] or 0)
                first_in = TimeUtils.parse(totals["first_in"])
                last_out = TimeUtils.parse(totals["last_out"])
                if int(totals["open_sessions"] or 0) > 0:
                    status = ATTENDANCE_OPEN
                    open_since = TimeUtils.parse(totals.get("open_since"))
                    if key == today_str and open_since:
                        minutes += TimeUtils.elapsed_minutes(open_since, now)
                elif totals["minutes"] is not None:
                    status = ATTENDANCE_CLOSED
            days.append(
                DailyBreakdown(
                    day=day,
                    minutes=minutes,
                    sessions=sessions,
                    time_in=first_in,
                    time_out=last_out,
                    status=status,
                )
            )

        goal = self.goal_minutes(employee)
        return WeekProgress(
            employee_id=employee.employee_id,
            employee_code=employee.employee_code,
            full_name=employee.full_name,
            department=employee.department,
            goal_minutes=goal,
            worked_minutes=worked,
            overtime_minutes=max(0, worked - goal) if goal else 0,
            daily_max_minutes=self.settings.settings.daily_max_minutes,
            days_worked=sum(1 for d in days if d.minutes > 0),
            days_timed_in=sum(1 for d in days if d.time_in is not None),
            week_start=window.start,
            week_end=window.end,
            days=days,
        )

    def employee_history(
        self, employee: Employee, start: date, end: date
    ) -> list[AttendanceRecord]:
        return self.repos.attendance.list_for_employee(
            employee.employee_id, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")
        )

    # -- dashboard -----------------------------------------------------------
    def dashboard(self, moment: datetime | None = None) -> DashboardSummary:
        clock = self.clock
        now = moment or self.now()
        today_str = now.strftime("%Y-%m-%d")
        window = clock.week_bounds()
        start, end = window.start.strftime("%Y-%m-%d"), window.end.strftime("%Y-%m-%d")

        self.refresh_missing_timeouts(now)
        try:
            self.auto_close_missing_timeouts(now)
        except Exception:  # pragma: no cover - the dashboard still draws
            pass

        employees = self.repos.employees.list_all(status="active")
        rows: list[EmployeeToday] = []
        today_minutes = 0
        week_minutes = 0
        goal_minutes = 0
        working = closed = missing = 0

        # Three queries for the whole crew instead of three per employee: this
        # loop runs on every dashboard repaint and on every clock minute.
        now_iso = TimeUtils.to_iso(now)
        records_today = self.repos.attendance.records_for_date(today_str)
        day_totals = self.repos.attendance.minutes_by_employee(
            today_str, today_str, now_iso
        )
        week_totals = self.repos.attendance.minutes_by_employee(start, end, now_iso)

        # One read for who is on which shift, then resolved per row below.
        assignments = self.repos.shifts.assignments_map()
        own_shifts = {int(row["shift_id"]): row for row in self.repos.shifts.list_all()}
        org_shift = self.organisation_shift()
        leaves_today = self.repos.leave.for_date(today_str)
        work_day = now.date()

        for employee in employees:
            record = records_today.get(employee.employee_id)
            emp_goal = self.goal_minutes(employee)
            goal_minutes += emp_goal
            day_minutes = day_totals.get(employee.employee_id, 0)
            wk_minutes = week_totals.get(employee.employee_id, 0)
            today_minutes += day_minutes
            week_minutes += wk_minutes

            shift_ids = assignments.get(employee.employee_id, [])
            if shift_ids:
                shifts = []
                for shift_id in shift_ids:
                    row = own_shifts.get(shift_id)
                    if row is None:
                        continue
                    shift = Shift.from_row(row)
                    if shift.covers(work_day):
                        shifts.append(shift)
            else:
                shifts = [org_shift]
            schedule_text = self._schedule_text(employee, record, now, shifts)
            leave_row = leaves_today.get(employee.employee_id)
            if leave_row is not None:
                schedule_text = f"On leave ({leave_label(leave_row['kind'])})"

            status = AttendanceStatus.NOT_IN
            missing_flag = False
            if record is not None:
                if record.status == ATTENDANCE_MISSING:
                    status = ATTENDANCE_MISSING
                    missing_flag = True
                    missing += 1
                elif record.is_open:
                    status = ATTENDANCE_OPEN
                    working += 1
                elif record.time_out:
                    status = ATTENDANCE_CLOSED
                    closed += 1

            rows.append(
                EmployeeToday(
                    employee=employee,
                    today_minutes=day_minutes,
                    week_minutes=wk_minutes,
                    goal_minutes=emp_goal,
                    status=status,
                    time_in=TimeUtils.parse(record.time_in) if record else None,
                    time_out=TimeUtils.parse(record.time_out) if record else None,
                    missing=missing_flag,
                    source=record.source if record is not None else "",
                    schedule=schedule_text,
                )
            )

        counts = self.repos.employees.count_by_status()
        return DashboardSummary(
            active_employees=counts.get("active", 0),
            inactive_employees=counts.get("inactive", 0),
            currently_working=working,
            timed_out=closed,
            missing_time_out=missing,
            not_in=max(0, len(rows) - working - closed - missing),
            today_minutes=today_minutes,
            week_minutes=week_minutes,
            week_goal_minutes=goal_minutes,
            rows=rows,
            week_label=clock.week_label(),
        )

    # -- schedules -----------------------------------------------------------
    def schedule_notes(
        self, records: list[AttendanceRecord], moment: datetime | None = None
    ) -> dict[int, str]:
        """The Schedule column text for a batch of records, in one pass.

        The attendance screens used to resolve leave, the assigned shift and
        the schedule verdict separately for every visible row - three reads
        on a day with the whole crew in. This reads the shift assignments,
        the shift list and each day's leave once, then reuses them. Any
        problem with one row degrades to ``-``, as it did before, so a broken
        schedule can never eat the table.
        """
        notes: dict[int, str] = {}
        if not records:
            return notes

        clock_now = moment or self.now()
        try:
            org_shift = self.organisation_shift()
            assignments = self.repos.shifts.assignments_map()
            own_shifts = {
                int(row["shift_id"]): Shift.from_row(row)
                for row in self.repos.shifts.list_all()
            }
        except Exception:  # pragma: no cover - the table must still draw
            return {record.attendance_id: "-" for record in records}

        # A split shift has several session rows for one employee/day. Resolve
        # the day once, then copy its verdict to each visible session.
        grouped: dict[tuple[int, str], list[AttendanceRecord]] = {}
        for record in records:
            grouped.setdefault((record.employee_id, record.work_date), []).append(record)

        leaves_by_day: dict[str, dict[int, dict]] = {}
        for (employee_id, work_date), sessions in grouped.items():
            try:
                day = date.fromisoformat(work_date)
                if work_date not in leaves_by_day:
                    leaves_by_day[work_date] = self.repos.leave.for_date(work_date)
                leave_row = leaves_by_day[work_date].get(employee_id)
                if leave_row is not None:
                    text = f"On leave ({leave_label(leave_row['kind'])})"
                else:
                    shift_ids = assignments.get(employee_id, [])
                    if shift_ids:
                        shifts = [
                            own_shifts[shift_id]
                            for shift_id in shift_ids
                            if shift_id in own_shifts
                            and own_shifts[shift_id].covers(day)
                        ]
                    else:
                        shifts = [org_shift]
                    if not shifts:
                        text = "Day off"
                    else:
                        day_record = AttendanceDay.from_sessions(sessions)
                        issues = self.schedule_issues(
                            employee_id,
                            day,
                            day_record,
                            shifts=shifts,
                            moment=clock_now,
                            on_leave=False,
                        )
                        text = ", ".join(issues) if issues else "-"
            except Exception:  # pragma: no cover - the table must still draw
                text = "-"
            for record in sessions:
                notes[record.attendance_id] = text
        return notes

    def assigned_shifts(self, employee_id: int) -> list[Shift]:
        """Every named shift assigned to the employee, sorted by name."""
        return [
            Shift.from_row(row)
            for row in self.repos.shifts.assignments_for(employee_id)
        ]

    def assigned_shift(self, employee_id: int) -> Shift | None:
        """The first assigned shift, kept for single-shift callers."""
        shifts = self.assigned_shifts(employee_id)
        return shifts[0] if shifts else None

    def organisation_shift(self) -> Shift:
        """The Settings-wide shift as a Shift value; it applies every day.

        The tardiness report has always measured late and absent against
        this pair of times on every date, and employees without their own
        assignment keep that rule.
        """
        settings = self.settings.settings
        return Shift(
            shift_id=0,
            name="Organisation shift",
            start_time=settings.shift_start,
            end_time=settings.shift_end,
            days=",".join(str(day) for day in range(7)),
        )

    def scheduled_shifts(
        self, employee_id: int, day: date, organiser: Shift | None = None
    ) -> list[Shift]:
        """The shift blocks that govern this employee on this day.

        Their assigned shifts on days those shifts cover; the organisation
        shift on every day when they have no assignment; an empty list (a day
        off) when their assigned shifts do not cover the date.
        """
        own = self.assigned_shifts(employee_id)
        if own:
            return [shift for shift in own if shift.covers(day)]
        return [organiser or self.organisation_shift()]

    def scheduled_shift(
        self, employee_id: int, day: date, organiser: Shift | None = None
    ) -> Shift | None:
        """The first block that governs this employee, or None on a day off."""
        shifts = self.scheduled_shifts(employee_id, day, organiser)
        return shifts[0] if shifts else None

    def schedule_metrics(
        self,
        employee_id: int,
        day: date,
        record: AttendanceDay | AttendanceRecord | None = None,
        shift: Shift | None = None,
        shifts: list[Shift] | None = None,
        moment: datetime | None = None,
        on_leave: bool | None = None,
    ) -> ScheduleMetrics:
        """Evaluate every scheduled block for one employee and day.

        Late is measured from each block's start, early-out from each block's
        end, and ``missing_minutes`` is the scheduled time no session covers.
        A session that spans the gap between two blocks covers both; a person
        who works outside a block does not get credit for it.
        """
        if shifts is None:
            if shift is not None:
                shifts = [shift]
            else:
                shifts = self.scheduled_shifts(employee_id, day)
        metrics = ScheduleMetrics(block_count=len(shifts))
        if not shifts:
            return metrics
        # Approved leave stands the whole schedule down for that day,
        # whatever the employee actually did (hours still record normally).
        if on_leave is None:
            on_leave = (
                self.repos.leave.on_date(
                    employee_id, day.strftime("%Y-%m-%d")
                )
                is not None
            )
        if on_leave:
            return metrics

        if record is None:
            record = self.repos.attendance.get_for_date(
                employee_id, day.strftime("%Y-%m-%d")
            )
        if isinstance(record, AttendanceDay):
            day_record = record
        elif record is not None:
            day_record = AttendanceDay.from_sessions([record])
        else:
            day_record = AttendanceDay(
                employee_id=employee_id, work_date=day.isoformat()
            )
        sessions = day_record.sessions
        metrics.has_sessions = bool(sessions)

        clock = self.clock
        now = moment or self.now()
        grace = self.settings.settings.grace_period_minutes
        total_worked = 0
        for session in sessions:
            start = TimeUtils.parse(session.time_in)
            if start is None:
                continue
            end = TimeUtils.parse(session.time_out) if session.time_out else now
            if end is not None:
                total_worked += max(0, TimeUtils.elapsed_minutes(start, end))

        for scheduled in shifts:
            window_start, window_end = scheduled_window(scheduled, day)
            block_minutes = scheduled.duration_minutes()
            overlaps: list[tuple[AttendanceRecord, datetime, datetime]] = []
            for session in sessions:
                start = TimeUtils.parse(session.time_in)
                if start is None:
                    continue
                end = TimeUtils.parse(session.time_out) if session.time_out else now
                if end is None:
                    end = now
                overlap_start = max(start, window_start)
                overlap_end = min(end, window_end)
                if overlap_end > overlap_start:
                    overlaps.append((session, overlap_start, overlap_end))

            if not overlaps:
                # A scan can arrive exactly at the moment we evaluate it, so
                # the open interval is zero length. Its start still decides
                # lateness; only an actually missing session is a no-show.
                starts = [
                    value
                    for value in (
                        TimeUtils.parse(session.time_in) for session in sessions
                    )
                    if value is not None and window_start <= value < window_end
                ]
                if starts:
                    first_start = min(starts)
                    if first_start > window_start + timedelta(minutes=grace):
                        late = (
                            TimeUtils.elapsed_minutes(window_start, first_start)
                            - grace
                        )
                        if late > 0:
                            metrics.late_minutes += late
                    continue
                if now > window_start + timedelta(minutes=grace):
                    metrics.absent_blocks += 1
                    metrics.missing_minutes += block_minutes
                continue

            first_start = min(item[1] for item in overlaps)
            last_end = max(item[2] for item in overlaps)
            any_open = any(item[0].is_open for item in overlaps)

            if first_start > window_start + timedelta(minutes=grace):
                late = TimeUtils.elapsed_minutes(window_start, first_start) - grace
                if late > 0:
                    metrics.late_minutes += late
            if (
                not any_open
                and last_end < window_end - timedelta(minutes=grace)
            ):
                early = TimeUtils.elapsed_minutes(last_end, window_end) - grace
                if early > 0:
                    metrics.early_minutes += early

            # One shift keeps the old whole-day behaviour: early arrival can
            # offset an early departure, and the shortfall is measured against
            # total time worked. A split shift is judged block by block, so
            # time in one block cannot paper over a gap in another.
            if len(shifts) == 1:
                metrics.missing_minutes = max(0, block_minutes - total_worked)
            elif not any_open or now > window_end:
                covered = sum(
                    TimeUtils.elapsed_minutes(item[1], item[2])
                    for item in overlaps
                )
                metrics.missing_minutes += max(0, block_minutes - covered)

        if metrics.late_minutes:
            metrics.issues.append(f"Late {clock.short_duration(metrics.late_minutes)}")
        if metrics.early_minutes:
            metrics.issues.append(
                f"Early out {clock.short_duration(metrics.early_minutes)}"
            )
        if metrics.absent_blocks:
            if metrics.absent_blocks == 1 and metrics.block_count == 1:
                metrics.issues.append("No show")
            else:
                plural = "s" if metrics.absent_blocks != 1 else ""
                metrics.issues.append(f"No show ({metrics.absent_blocks} block{plural})")
        return metrics

    def schedule_issues(
        self,
        employee_id: int,
        day: date,
        record: AttendanceDay | AttendanceRecord | None = None,
        shift: Shift | None = None,
        shifts: list[Shift] | None = None,
        moment: datetime | None = None,
        on_leave: bool | None = None,
    ) -> list[str]:
        """Late / Early out / No show against the day's schedule, grace aware.

        ``shift`` is the old single-block entry point; ``shifts`` accepts the
        list a split shift needs. An unclosed session is not an early out;
        the Missing Time Out pill covers that state.
        """
        return self.schedule_metrics(
            employee_id,
            day,
            record=record,
            shift=shift,
            shifts=shifts,
            moment=moment,
            on_leave=on_leave,
        ).issues

    def late_scans(self, start: date, end: date) -> list[tuple[int, str]]:
        """Every late scan in the window as (employee_id, work_date) pairs.

        A record counts as late when its time-in runs past that day's
        schedule plus the grace period - the same rule the tardiness report
        applies. Approved leave excuses the day, and an employee without an
        assignment is measured against the organisation shift. Everything
        is resolved in one pass of bulk reads, so callers may use this on
        every repaint.
        """
        if end < start:
            start, end = end, start
        start_key = start.strftime("%Y-%m-%d")
        end_key = end.strftime("%Y-%m-%d")
        now = self.now()

        days = self.repos.attendance.days_for_range(start_key, end_key)
        if not days:
            return []
        on_leave = set(self.repos.leave.for_range(start_key, end_key).keys())
        own = {int(row["shift_id"]): Shift.from_row(row) for row in self.repos.shifts.list_all()}
        assignments = self.repos.shifts.assignments_map()
        organiser = self.organisation_shift()

        late: list[tuple[int, str]] = []
        for day_record in days:
            key = day_record.work_date
            try:
                day = date.fromisoformat(key)
            except ValueError:
                continue
            if (day_record.employee_id, key) in on_leave:
                continue
            shift_ids = assignments.get(day_record.employee_id, [])
            if shift_ids:
                shifts = [
                    own[shift_id]
                    for shift_id in shift_ids
                    if shift_id in own and own[shift_id].covers(day)
                ]
            else:
                shifts = [organiser]
            if not shifts:
                continue
            # A test or a correction can record a scan just ahead of the
            # service clock. Judge lateness at the latest scan on the day so
            # that scan is still compared with its block.
            session_times = [
                TimeUtils.parse(session.time_in)
                for session in day_record.sessions
                if session.time_in
            ]
            day_now = max(
                [now] + [value for value in session_times if value is not None]
            )
            metrics = self.schedule_metrics(
                day_record.employee_id,
                day,
                record=day_record,
                shifts=shifts,
                moment=day_now,
                on_leave=False,
            )
            if metrics.late_minutes > 0:
                late.append((day_record.employee_id, key))
        return late

    def lateness_by_day(self, start: date, end: date) -> dict[str, int]:
        """Late first scans per day across the whole crew."""
        by_day: dict[str, int] = {}
        for _employee_id, key in self.late_scans(start, end):
            by_day[key] = by_day.get(key, 0) + 1
        return by_day

    def late_arrivals_by_employee(self, start: date, end: date) -> dict[int, int]:
        """Late scans per employee across the window."""
        by_employee: dict[int, int] = {}
        for employee_id, _key in self.late_scans(start, end):
            by_employee[employee_id] = by_employee.get(employee_id, 0) + 1
        return by_employee

    def _schedule_text(
        self,
        employee,
        record: AttendanceDay | None,
        now: datetime,
        shifts: list[Shift],
    ) -> str:
        """One dashboard cell: the day's schedule verdict or "-"."""
        if not shifts:
            return "Day off"
        try:
            issues = self.schedule_issues(
                employee.employee_id,
                now.date(),
                record,
                shifts=shifts,
                moment=now,
            )
        except Exception:  # pragma: no cover - a broken schedule must not eat the table
            return "-"
        return ", ".join(issues) if issues else "-"

    # -- housekeeping --------------------------------------------------------
    def missing_timeout_threshold(self, moment: datetime | None = None) -> datetime:
        """When an unclosed session should be flagged (shift end + grace)."""
        now = moment or self.now()
        clock = self.clock
        try:
            shift_end = clock.parse_time_of_day(self.settings.settings.shift_end)
        except ValueError:
            shift_end = now.replace(hour=17, minute=0, second=0)
        threshold = now.replace(hour=shift_end.hour, minute=shift_end.minute, second=0)
        return threshold + timedelta(minutes=self.settings.settings.grace_period_minutes)

    def refresh_missing_timeouts(self, moment: datetime | None = None) -> int:
        """Flag open sessions that have run past their block end + grace.

        A split shift has more than one end time. The session is matched to
        the block it started in, or to the next block when it started in the
        gap, so a forgotten morning session is flagged at lunchtime instead
        of waiting for the afternoon block to finish.
        """
        now = moment or self.now()
        grace = timedelta(minutes=self.settings.settings.grace_period_minutes)
        organiser = self.organisation_shift()
        flagged = 0
        for record in self.repos.attendance.open_sessions():
            time_in = TimeUtils.parse(record.time_in)
            if time_in is None:
                continue
            try:
                work_day = date.fromisoformat(record.work_date)
            except ValueError:
                work_day = time_in.date()
            shifts = self.scheduled_shifts(record.employee_id, work_day, organiser)
            if not shifts:
                # Worked on a scheduled day off: still do not leave the
                # session open forever. The organisation shift is the fallback.
                shifts = [organiser]
            windows = [
                scheduled_window(shift, work_day) for shift in shifts
            ]
            containing = [
                end for start, end in windows if start <= time_in < end
            ]
            if containing:
                limit = min(containing) + grace
            else:
                upcoming = [end for start, end in windows if time_in < start]
                fallback_end = max(end for _, end in windows)
                limit = (min(upcoming) if upcoming else fallback_end) + grace
            if now > limit and record.status != ATTENDANCE_MISSING:
                self.repos.attendance.set_status(record.attendance_id, ATTENDANCE_MISSING)
                flagged += 1
        return flagged

    def auto_close_deadline(self, time_in: datetime, moment: datetime) -> datetime:
        """The instant a session started at ``time_in`` should switch itself off.

        The configured daily moment on the day the session began; an
        overnight session clocked in after that moment is cut off the next
        day at the same time instead of the same night.
        """
        try:
            cutoff = self.clock.parse_time_of_day(self.settings.settings.auto_close_time)
        except (ValueError, AttributeError):
            cutoff = time(hour=23, minute=59)
        deadline = time_in.replace(hour=cutoff.hour, minute=cutoff.minute, second=0, microsecond=0)
        if deadline <= time_in:
            deadline += timedelta(days=1)
        return deadline

    def auto_close_missing_timeouts(self, moment: datetime | None = None) -> int:
        """Close forgotten sessions at the configured daily time, audited.

        Runs again wherever the app looks at attendance, so an overnight
        session left open yesterday is closed the next time codes are scanned
        or the dashboard is opened - even if VardiaShift was shut off at the
        cutoff moment. Returns the number of sessions closed now.
        """
        if not self.settings.settings.auto_close_missing_timeout:
            return 0
        now = moment or self.now()
        clock = self.clock
        closed = 0
        for record in self.repos.attendance.open_sessions():
            time_in = TimeUtils.parse(record.time_in) if record.time_in else None
            if time_in is None:
                continue
            deadline = self.auto_close_deadline(time_in, now)
            if now <= deadline:
                continue
            minutes = TimeUtils.elapsed_minutes(time_in, deadline)
            note = (
                f"Auto time-out at {clock.format_time(deadline.isoformat())} "
                "(no time-out was scanned; for review)"
            )
            self.repos.attendance.close_session(
                record.attendance_id, TimeUtils.to_iso(deadline), minutes, note, "auto"
            )
            self.repos.audit.log(
                ACTION_AUTO_CLOSE,
                admin_username="system",
                entity_type="attendance",
                entity_id=record.attendance_id,
                description=(
                    f"Auto-closed session for {record.full_name} ({record.work_date}) "
                    f"- no time-out was scanned"
                ),
                old_value=f"Time Out: None (open since {record.time_in})",
                new_value=f"Time Out: {TimeUtils.to_iso(deadline)} ({minutes} min)",
                reason=note,
                severity=SEVERITY_WARNING,
            )
            closed += 1
        return closed

    def open_sessions(self) -> list[AttendanceRecord]:
        return self.repos.attendance.open_sessions()

    # -- corrections ---------------------------------------------------------
    def correct_attendance(
        self,
        attendance_id: int,
        admin_username: str,
        time_in: str | None = None,
        time_out: str | None = None,
        status: str = ATTENDANCE_CLOSED,
        reason: str = "",
    ) -> AttendanceRecord:
        record = self.repos.attendance.get(attendance_id)
        if record is None:
            raise ValueError("That attendance record no longer exists.")

        if not reason.strip():
            raise ValueError("Please provide a reason for this correction.")

        clock = self.clock
        new_in = time_in if time_in is not None else record.time_in
        new_out = time_out if time_out is not None else record.time_out

        if new_in is None and new_out is None:
            raise ValueError("A record must have at least a time in.")
        if new_in and new_out:
            start = clock.parse(new_in)
            end = clock.parse(new_out)
            if start and end:
                reference = end.replace(hour=start.hour, minute=start.minute)
                if end < reference:
                    raise ValueError("Time out must be after time in.")

        duration = self.repos.attendance.update_session(
            attendance_id,
            time_in=new_in,
            time_out=new_out,
            status=status if new_out else ATTENDANCE_OPEN,
            corrected_by=admin_username,
            note=(record.note + (" • " if record.note else "") + f"Corrected: {reason}").strip(),
        )
        self.repos.audit.log(
            ACTION_ATTENDANCE_CORRECT,
            admin_username=admin_username,
            entity_type="attendance",
            entity_id=attendance_id,
            description=(
                f"Modified attendance for {record.full_name} ({record.employee_code}) "
                f"on {clock.format_date(record.work_date)}"
            ),
            old_value=(
                f"Time In: {clock.format_time(record.time_in)} | "
                f"Time Out: {record.time_out or 'None'} | "
                f"Duration: {clock.format_duration(record.duration_minutes)} | "
                f"Status: {record.status_label}"
            ),
            new_value=(
                f"Time In: {clock.format_time(new_in)} | "
                f"Time Out: {clock.format_time(new_out)} | "
                f"Duration: {clock.format_duration(duration)} | "
                f"Status: {(status if new_out else ATTENDANCE_OPEN).title()}"
            ),
            reason=reason,
            severity=SEVERITY_CRITICAL,
        )
        updated = self.repos.attendance.get(attendance_id)
        assert updated is not None
        return updated

    def add_missing_session(
        self,
        employee: Employee,
        work_date: str,
        time_in: str,
        time_out: str,
        admin_username: str,
        reason: str,
    ) -> AttendanceRecord:
        if not reason.strip():
            raise ValueError("Please provide a reason for this correction.")
        new_start = TimeUtils.parse(time_in)
        new_end = TimeUtils.parse(time_out)
        existing_sessions = self.repos.attendance.sessions_for_date(
            employee.employee_id, work_date
        )
        if new_start is not None and new_end is not None:
            for session in existing_sessions:
                stored_start = TimeUtils.parse(session.time_in)
                stored_end = TimeUtils.parse(session.time_out)
                if stored_start is None:
                    continue
                if stored_end is None:
                    stored_end = new_end
                if new_start < stored_end and stored_start < new_end:
                    return self.correct_attendance(
                        session.attendance_id,
                        admin_username,
                        time_in=time_in,
                        time_out=time_out,
                        reason=reason,
                    )
        if any(session.is_open for session in existing_sessions):
            raise ValueError(
                "That day already has an open session. Close it before adding "
                "another session."
            )
        try:
            attendance_id = self.repos.attendance.create_record_for_date(
                employee.employee_id, work_date, time_in, time_out,
                admin_username, f"Added: {reason}",
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "That day already has an open session. Close it before adding "
                "another session."
            ) from exc
        clock = self.clock
        self.repos.audit.log(
            ACTION_ATTENDANCE_CORRECT,
            admin_username=admin_username,
            entity_type="attendance",
            entity_id=attendance_id,
            description=(
                f"Added missing attendance for {employee.full_name} "
                f"({employee.employee_code}) on {clock.format_date(work_date)}"
            ),
            old_value="No record",
            new_value=(
                f"Time In: {clock.format_time(time_in)} | "
                f"Time Out: {clock.format_time(time_out)}"
            ),
            reason=reason,
            severity=SEVERITY_CRITICAL,
        )
        created = self.repos.attendance.get(attendance_id)
        assert created is not None
        return created

    def delete_attendance(
        self, attendance_id: int, admin_username: str, reason: str
    ) -> AttendanceRecord:
        record = self.repos.attendance.get(attendance_id)
        if record is None:
            raise ValueError("That attendance record no longer exists.")
        if not reason.strip():
            raise ValueError("Please provide a reason for deleting this record.")
        clock = self.clock
        self.repos.attendance.delete(attendance_id)
        self.repos.audit.log(
            ACTION_ATTENDANCE_CORRECT,
            admin_username=admin_username,
            entity_type="attendance",
            entity_id=attendance_id,
            description=(
                f"Deleted attendance record for {record.full_name} "
                f"({record.employee_code}) on {clock.format_date(record.work_date)}"
            ),
            old_value=(
                f"Time In: {clock.format_time(record.time_in)} | "
                f"Time Out: {record.time_out or 'None'}"
            ),
            new_value="Record removed",
            reason=reason,
            severity=SEVERITY_CRITICAL,
        )
        return record

    def audit_history_for_attendance(self, attendance_id: int):
        return self.repos.audit.entries_for_entity("attendance", attendance_id)