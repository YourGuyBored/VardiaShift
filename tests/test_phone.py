"""Local-network phone attendance: server lifecycle, check-in flow, security."""

from __future__ import annotations

import re
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from app.phone.server import (
    CHECKIN_PATH_PREFIX,
    PhoneServer,
    lan_ip,
    phone_base_url,
)


def make_server(context, port: int = 0) -> PhoneServer:
    server = PhoneServer(context)
    ok, message = server.start(port)
    assert ok, message
    return server


def base(server: PhoneServer) -> str:
    return f"http://127.0.0.1:{server.port}"


def get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def post(url: str, nonce: str, action: str = "") -> tuple[int, str]:
    payload = {"nonce": nonce}
    if action:
        payload["action"] = action
    data = urllib.parse.urlencode(payload).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def nonce_from(page: str, action: str | None = None) -> str:
    """Pull the nonce for one button.

    Each button carries its own single-use nonce, so tests must ask for the
    one belonging to the action they intend to press.
    """
    if action is None:
        match = re.search(r"name='nonce' value='([^']+)'", page)
        assert match, "check-in page must carry a single-use nonce"
        return match.group(1)
    pattern = (
        r"name='nonce' value='([^']+)'>"
        r"<input type='hidden' name='action' value='" + re.escape(action) + r"'>"
    )
    match = re.search(pattern, page)
    assert match, f"check-in page must carry a nonce for the {action} button"
    return match.group(1)


@pytest.fixture
def phone_employee(context, admin, frozen):
    return context.employees.create(
        "EMP-001", "Juan Dela Cruz", "IT", "Student Assistant", admin_username="admin"
    )


@pytest.fixture
def running(context, admin, phone_employee):
    context.settings.set("phone_enabled", True, "admin")
    server = make_server(context)
    yield server, phone_employee
    server.stop()


# -- lifecycle ---------------------------------------------------------------
def test_disabled_service_answers_403(context):
    context.settings.set("phone_enabled", False, "admin")
    server = make_server(context)
    try:
        code, body = get(f"http://127.0.0.1:{server.port}/")
        assert code == 403
        assert "turned off" in body
    finally:
        server.stop()


def test_server_starts_and_stops(context):
    server = PhoneServer(context)
    assert server.running is False
    ok, message = server.start(0)
    assert ok, message
    assert server.running is True
    assert server.port > 0
    server.stop()
    assert server.running is False
    server.stop()  # stopping twice is harmless


def test_double_start_is_idempotent(context):
    server = PhoneServer(context)
    first_ok, _ = server.start(0)
    second_ok, _ = server.start(0)
    assert first_ok and second_ok
    assert server.running is True
    server.stop()


def test_unusable_port_fails_gracefully(context):
    blocker = make_server(context)
    try:
        second = PhoneServer(context)
        ok, message = second.start(blocker.port)
        assert ok is False
        assert "Could not listen" in message
        assert second.running is False
    finally:
        blocker.stop()


def test_context_shutdown_stops_the_server(context):
    server = make_server(context)
    context.phone = server
    context.shutdown()
    assert server.running is False


def test_landing_page(running):
    server, _employee = running
    code, body = get(base(server) + "/")
    assert code == 200
    assert "check-in" in body.lower()


# -- check-in flow -----------------------------------------------------------
def test_phone_time_in_and_out(running, frozen):
    server, employee = running
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, page = get(url)
    assert code == 200
    assert "Juan Dela Cruz" in page
    assert "Time in" in page
    assert "Time out" in page

    code, body = post(url, nonce_from(page, "time_in"), "time_in")
    assert code == 200
    assert "TIME-IN RECORDED" in body

    record = running[0]._context.attendance.record_for_today(employee)
    assert record is not None
    assert record.source == "phone"
    assert record.status == "closed" or record.time_out is None

    code, page = get(url)
    assert code == 200

    code, body = post(url, nonce_from(page, "time_out"), "time_out")
    assert code == 200
    assert "TIME-OUT RECORDED" in body
    assert "Worked" in body

    closed = running[0]._context.attendance.record_for_today(employee)
    assert closed.time_out is not None
    assert closed.duration_minutes == 0  # frozen clock: in and out at 10:00


def test_time_out_page_shows_hours_and_weekly_progress(running, frozen):
    server, employee = running
    context = running[0]._context
    context.attendance.time_in(employee, frozen.at(9, 0), source="qr")
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, body = post(url, nonce_from(get(url)[1], "time_out"), "time_out")
    assert code == 200
    assert "TIME-OUT RECORDED" in body
    assert "Worked" in body
    assert "This week" in body


def test_second_time_in_same_day_starts_a_split_session(running, frozen):
    """A completed block can be followed by another block on the same day."""
    server, employee = running
    context = running[0]._context
    context.attendance.time_in(employee, frozen.at(9, 0))
    context.attendance.time_out(employee, frozen.at(9, 30))
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, body = post(url, nonce_from(get(url)[1], "time_in"), "time_in")
    assert code == 200
    assert "TIME-IN RECORDED" in body

    sessions = context.repositories.attendance.list_for_range(
        "2000-01-01", "2099-12-31"
    )
    assert len(sessions) == 2
    assert sessions[0].duration_minutes == 30
    assert sessions[1].time_out is None


def test_unknown_token_gets_generic_404(running):
    server, _employee = running
    code, body = get(f"{base(server)}{CHECKIN_PATH_PREFIX}{'x' * 24}")
    assert code == 404
    assert "not recognised" in body.lower()
    assert "Juan" not in body


def test_revoked_token_stops_working(running):
    server, employee = running
    context = server._context
    stale = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    updated = context.employees.regenerate_qr_token(employee, "admin")
    assert updated.qr_token != employee.qr_token
    code, _body = get(stale)
    assert code == 404

    fresh = f"{base(server)}{CHECKIN_PATH_PREFIX}{updated.qr_token}"
    code, page = get(fresh)
    assert code == 200
    assert "Juan Dela Cruz" in page


def test_deactivated_employee_cannot_check_in(running):
    server, employee = running
    context = server._context
    context.employees.deactivate(employee, "admin")
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    code, body = post(url, nonce_from(get(url)[1], "time_in"), "time_in")
    assert code == 200
    assert "inactive" in body.lower()
    assert context.repositories.attendance.list_for_range("2000-01-01", "2099-12-31") == []


def test_replayed_nonce_is_rejected(running, frozen):
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    nonce = nonce_from(get(url)[1], "time_in")

    code, _body = post(url, nonce, "time_in")
    assert code == 200
    assert context.attendance.record_for_today(employee) is not None

    # Same button tap arriving twice: the nonce is spent.
    code, body = post(url, nonce, "time_in")
    assert code == 404
    records = context.repositories.attendance.list_for_range("2000-01-01", "2099-12-31")
    assert len(records) == 1


def test_missing_nonce_is_rejected(running, frozen):
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    code, _body = post(url, "", "time_in")
    assert code == 404
    assert context.attendance.record_for_today(employee) is None


def test_stale_nonce_is_rejected(running, monkeypatch):
    server, employee = running
    import app.phone.server as phone_module

    monkeypatch.setattr(phone_module, "NONCE_TTL_SECONDS", -1)
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    code, page = get(url)
    assert code == 200
    code, _body = post(url, nonce_from(page, "time_in"), "time_in")
    assert code == 404


def test_repeated_failures_are_throttled(running, monkeypatch):
    server, _employee = running
    import app.phone.server as phone_module

    monkeypatch.setattr(phone_module, "MAX_FAILURES_BEFORE_THROTTLE", 3)
    bad = f"{base(server)}{CHECKIN_PATH_PREFIX}{'z' * 24}"
    for _ in range(3):
        code, _body = get(bad)
        assert code == 404
    code, body = get(bad)
    assert code == 429
    assert "Too many attempts" in body


def test_success_resets_the_failure_counter(running, monkeypatch):
    server, employee = running
    import app.phone.server as phone_module

    monkeypatch.setattr(phone_module, "MAX_FAILURES_BEFORE_THROTTLE", 3)
    bad = f"{base(server)}{CHECKIN_PATH_PREFIX}{'z' * 24}"
    get(bad)
    get(bad)
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    code, _body = post(url, nonce_from(get(url)[1], "time_in"), "time_in")
    assert code == 200
    # Two old failures were forgiven by the success; two more stay under the limit.
    get(bad)
    code, _body = get(bad)
    assert code == 404


# -- concurrency -------------------------------------------------------------
def test_simultaneous_time_ins_record_exactly_once(running, frozen):
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    nonces = [nonce_from(get(url)[1], "time_in") for _ in range(8)]

    results: list = []
    barrier = threading.Barrier(len(nonces))

    def attempt(nonce: str) -> None:
        barrier.wait(timeout=10)
        try:
            results.append(post(url, nonce, "time_in"))
        except Exception as exc:  # pragma: no cover - must not happen
            results.append(("exception", str(exc)))

    threads = [threading.Thread(target=attempt, args=(nonce,)) for nonce in nonces]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == len(nonces)
    successes = [r for r in results if r[1].find("TIME-IN RECORDED") >= 0]
    assert len(successes) == 1, f"expected exactly one success, got {len(results)}: {results}"
    records = context.repositories.attendance.list_for_range("2000-01-01", "2099-12-31")
    assert len(records) == 1
    assert all("Traceback" not in body and "IntegrityError" not in body for _, body in results)


def test_simultaneous_time_outs_are_idempotent(running, frozen):
    server, employee = running
    context = server._context
    context.attendance.time_in(employee, frozen.at(9, 0))
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    nonces = [nonce_from(get(url)[1], "time_out") for _ in range(5)]

    results: list = []
    barrier = threading.Barrier(len(nonces))

    def attempt(nonce: str) -> None:
        barrier.wait(timeout=10)
        results.append(post(url, nonce, "time_out"))

    threads = [threading.Thread(target=attempt, args=(nonce,)) for nonce in nonces]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 5
    assert sum(1 for _, body in results if "TIME-OUT RECORDED" in body) == 1
    record = context.attendance.record_for_today(employee)
    assert record.time_out is not None


# -- dashboard & reports -----------------------------------------------------
def test_phone_attendance_shows_phone_source(running, frozen):
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"
    post(url, nonce_from(get(url)[1], "time_in"), "time_in")

    summary = context.attendance.dashboard()
    assert summary.rows[0].source == "phone"

    report = context.reports.daily_report(frozen.reference.date(), employee.employee_id)
    source_index = report.headers.index("Source")
    assert report.rows[0][source_index] == "Phone"


# -- explicit check-out button ----------------------------------------------
def test_page_offers_both_buttons_with_separate_nonces(running):
    """The check-in page must give a real check-out choice, not one auto button."""
    server, employee = running
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, page = get(url)
    assert code == 200
    assert ">Time in<" in page
    assert ">Time out<" in page
    in_nonce = nonce_from(page, "time_in")
    out_nonce = nonce_from(page, "time_out")
    assert in_nonce != out_nonce


def test_check_out_button_works_while_clocked_in(running, frozen):
    server, employee = running
    context = server._context
    context.attendance.time_in(employee, frozen.at(9, 0), source="qr")
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, page = get(url)
    assert code == 200
    code, body = post(url, nonce_from(page, "time_out"), "time_out")
    assert code == 200
    assert "TIME-OUT RECORDED" in body
    record = context.attendance.record_for_today(employee)
    assert record.time_out is not None
    assert record.source == "phone"


def test_time_out_button_without_a_session_is_refused(running, frozen):
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, page = get(url)
    assert code == 200
    code, body = post(url, nonce_from(page, "time_out"), "time_out")
    assert code == 200
    assert "Cannot record" in body or "not clocked in" in body.lower()
    assert context.attendance.record_for_today(employee) is None


def test_two_buttons_do_not_share_a_nonce(running, frozen):
    """Pressing Time in must not burn the Time out button's nonce."""
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, page = get(url)
    assert code == 200
    out_nonce = nonce_from(page, "time_out")

    code, _body = post(url, nonce_from(page, "time_in"), "time_in")
    assert code == 200

    code, body = post(url, out_nonce, "time_out")
    assert code == 200
    assert "TIME-OUT RECORDED" in body
    assert context.attendance.record_for_today(employee).time_out is not None


def test_missing_or_bogus_action_is_rejected(running, frozen):
    server, employee = running
    context = server._context
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    # No action field at all: the nonce is valid but nothing was requested.
    code, body = post(url, nonce_from(get(url)[1], "time_in"))
    assert code == 400
    assert "Unknown action" in body
    assert context.attendance.record_for_today(employee) is None

    # A forged action value is ignored rather than trusted.
    code, body = post(url, nonce_from(get(url)[1], "time_in"), "time_out'; DROP")
    assert code == 400
    assert "Unknown action" in body
    assert context.attendance.record_for_today(employee) is None


def test_time_in_button_refused_when_already_clocked_in(running, frozen):
    server, employee = running
    context = server._context
    context.attendance.time_in(employee, frozen.at(9, 0), source="qr")
    url = f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"

    code, page = get(url)
    assert code == 200
    code, body = post(url, nonce_from(page, "time_in"), "time_in")
    assert code == 200
    assert "Already Timed In" in body
    assert context.attendance.record_for_today(employee).time_out is None


# -- helpers -----------------------------------------------------------------
def test_lan_ip_helper_returns_none_or_address():
    address = lan_ip()
    assert address is None or isinstance(address, str)


def test_phone_base_url_prefers_live_port(context):
    url = phone_base_url(context.settings.settings)
    assert url.startswith("http://")
    assert ":8123" in url


def test_checkin_url_contains_no_personal_data(context, admin, phone_employee):
    url = context.qr.phone_checkin_url(phone_employee)
    assert phone_employee.qr_token in url
    assert "Juan" not in url
    assert "EMP-001" not in url
    assert url.startswith("http://")


def test_phone_qr_renders(context, admin, phone_employee, tmp_path):
    path = context.qr.render_phone_qr(phone_employee, tmp_path / "phone.png")
    assert path.is_file()
    assert path.stat().st_size > 1000


# -- scanning opens the browser automatically --------------------------------
def test_phone_qr_encodes_a_full_http_url(context, admin, phone_employee):
    """A phone camera only auto-opens a QR that holds a real http(s) URL."""
    from urllib.parse import urlsplit

    url = context.qr.phone_checkin_url(phone_employee)
    parts = urlsplit(url)
    assert parts.scheme in ("http", "https")
    # A hostname, not the "this-computer" placeholder or a bare path.
    assert parts.hostname
    assert parts.hostname != "this-computer"
    assert parts.netloc, "the QR must carry host and port, not just a path"
    assert parts.path.startswith(CHECKIN_PATH_PREFIX)


def test_no_lan_address_refuses_to_build_a_phone_qr(context, admin, phone_employee, monkeypatch):
    """A QR encoding an unresolvable host scans fine and opens nothing."""
    import app.phone.server as phone_module

    monkeypatch.setattr(phone_module, "lan_ip", lambda: None)

    with pytest.raises(phone_module.PhoneAddressError) as excinfo:
        context.qr.phone_checkin_url(phone_employee)
    assert "Wi-Fi" in str(excinfo.value)


def test_base_url_still_works_without_a_lan_address(monkeypatch):
    """On-screen display keeps its placeholder; only the QR path is strict."""
    import app.phone.server as phone_module

    monkeypatch.setattr(phone_module, "lan_ip", lambda: None)
    # Lenient helper keeps working for the settings panel.
    assert phone_module.phone_base_url(None).startswith("http://this-computer:")
    with pytest.raises(phone_module.PhoneAddressError):
        phone_module.phone_url_for_phone(None)


# -- address selection -------------------------------------------------------
def _candidates(monkeypatch, *addresses: str) -> None:
    """Pin the addresses the machine appears to have, best-found order."""
    import app.phone.server as phone_module

    monkeypatch.setattr(phone_module, "_ipv4_candidates", lambda: list(addresses))


def test_lan_address_prefers_a_real_lan_over_a_tunnel(monkeypatch):
    """A VPN that owns the default route must not become the phones' host.

    This is the "the page opens on the PC and nowhere else" bug: the tunnel
    address reaches this computer and no phone on the Wi-Fi.
    """
    import app.phone.server as phone_module

    _candidates(monkeypatch, "100.117.213.112", "192.168.1.50")
    assert phone_module.lan_ip() == "192.168.1.50"
    assert phone_module.lan_addresses()[0] == "192.168.1.50"


def test_lan_address_ignores_loopback_and_link_local(monkeypatch):
    import app.phone.server as phone_module

    _candidates(monkeypatch, "127.0.0.1", "169.254.10.10", "10.0.0.7")
    assert phone_module.lan_ip() == "10.0.0.7"
    assert "127.0.0.1" not in phone_module.lan_addresses()


def test_lan_address_is_none_when_only_loopback_exists(monkeypatch):
    import app.phone.server as phone_module

    _candidates(monkeypatch, "127.0.0.1")
    assert phone_module.lan_ip() is None
    assert phone_module.lan_addresses() == []


def test_phone_url_refuses_a_tunnel_only_address(monkeypatch):
    """A QR that only works on the PC itself must not be handed out."""
    import app.phone.server as phone_module

    _candidates(monkeypatch, "100.117.213.112")
    with pytest.raises(phone_module.PhoneAddressError) as excinfo:
        phone_module.phone_url_for_phone(None)
    assert "VPN" in str(excinfo.value)


# -- more than one network ---------------------------------------------------
def test_lan_urls_lists_every_address_with_the_same_port(monkeypatch):
    """Office cable and phone hotspot: both addresses must be offered."""
    import app.phone.server as phone_module

    _candidates(monkeypatch, "100.117.213.112", "192.168.137.1", "192.168.1.50")
    urls = phone_module.lan_urls(None, port=8123)
    assert urls == [
        "http://192.168.137.1:8123",
        "http://192.168.1.50:8123",
        "http://100.117.213.112:8123",
    ]


def test_lan_urls_uses_the_saved_port_when_one_is_not_given(monkeypatch):
    import app.phone.server as phone_module
    from app.models.settings import AppSettings

    _candidates(monkeypatch, "192.168.1.50")
    settings = AppSettings(values={"phone_port": 9000})
    assert phone_module.lan_urls(settings) == ["http://192.168.1.50:9000"]


def test_saved_link_host_is_used_for_phone_qr_codes(monkeypatch):
    """The admin can choose the network the phones join, not the best guess."""
    import app.phone.server as phone_module
    from app.models.settings import AppSettings

    _candidates(monkeypatch, "192.168.1.50", "192.168.137.1")
    settings = AppSettings(
        values={"phone_link_host": "192.168.137.1", "phone_port": 8123}
    )
    assert phone_module.phone_base_url(settings) == "http://192.168.137.1:8123"
    assert (
        phone_module.phone_url_for_phone(settings)
        == "http://192.168.137.1:8123"
    )


def test_saved_link_host_falls_back_when_this_computer_leaves_that_network(
    monkeypatch,
):
    """An unplugged cable must not keep printing QR codes for a dead address."""
    import app.phone.server as phone_module
    from app.models.settings import AppSettings

    _candidates(monkeypatch, "192.168.1.50")
    settings = AppSettings(
        values={"phone_link_host": "192.168.137.1", "phone_port": 8123}
    )
    assert phone_module.phone_link_host(settings) == ""
    assert phone_module.phone_base_url(settings) == "http://192.168.1.50:8123"
    warning = phone_module.phone_host_warning(settings)
    assert warning is not None
    assert "192.168.137.1" in warning


def test_saved_link_host_can_be_a_name(monkeypatch):
    """A name the office DNS resolves survives an address change."""
    import app.phone.server as phone_module
    from app.models.settings import AppSettings

    _candidates(monkeypatch, "192.168.1.50")
    settings = AppSettings(
        values={"phone_link_host": "vardiashift.local", "phone_port": 8123}
    )
    assert phone_module.phone_base_url(settings) == "http://vardiashift.local:8123"
    assert phone_module.phone_host_warning(settings) is None


@pytest.mark.parametrize(
    "value, expected",
    [
        ("192.168.1.50", "192.168.1.50"),
        (" vardiashift.local ", "vardiashift.local"),
        ("my-office-pc.lan", "my-office-pc.lan"),
        ("http://192.168.1.50", ""),
        ("192.168.1.50:8123", ""),
        ("192.168.1.50/c", ""),
        ("127.0.0.1", ""),
        ("169.254.10.10", ""),
        ("just-a-word", ""),
        ("", ""),
    ],
)
def test_normalize_phone_host_accepts_an_address_or_name_only(value, expected):
    from app.phone.server import normalize_phone_host

    assert normalize_phone_host(value) == expected


def test_settings_refuses_a_url_in_the_address_field(context, admin):
    with pytest.raises(ValueError) as excinfo:
        context.settings.set("phone_link_host", "http://192.168.1.50", "admin")
    assert "without http://" in str(excinfo.value)


def test_lan_warning_is_quiet_on_a_normal_network(monkeypatch):
    import app.phone.server as phone_module

    _candidates(monkeypatch, "192.168.1.50")
    assert phone_module.lan_warning() is None


def test_lan_warning_names_a_tunnel(monkeypatch):
    import app.phone.server as phone_module

    _candidates(monkeypatch, "100.117.213.112")
    warning = phone_module.lan_warning()
    assert warning is not None
    assert "VPN" in warning


def test_lan_warning_when_there_is_no_network(monkeypatch):
    import app.phone.server as phone_module

    _candidates(monkeypatch, "127.0.0.1")
    warning = phone_module.lan_warning()
    assert warning is not None
    assert "network" in warning


# -- auto-start --------------------------------------------------------------
def test_autostart_off_by_default(context):
    started, _message = context.maybe_autostart_phone()
    assert started is False
    assert context.phone.running is False


def test_autostart_honours_settings(context, admin):
    context.settings.set("phone_enabled", True, "admin")
    context.settings.set("phone_auto_start", True, "admin")
    context.settings.set("phone_port", 48123, "admin")
    try:
        started, _message = context.maybe_autostart_phone()
        assert started is True
        assert context.phone.running is True
        assert context.phone.port == 48123
    finally:
        context.phone.stop()
    assert context.phone.running is False


def test_autostart_needs_both_switches(context, admin):
    context.settings.set("phone_enabled", True, "admin")
    started, _message = context.maybe_autostart_phone()
    assert started is False
    assert context.phone.running is False


# -- allowed networks ---------------------------------------------------------
def post_fields(url: str, fields: dict[str, str]) -> tuple[int, str]:
    data = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def test_checkin_is_open_by_default(running):
    server, employee = running
    code, page = get(f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}")
    assert code == 200
    assert "Time in" in page
    assert "Enter your PIN" not in page


def test_other_networks_are_refused(running):
    server, employee = running
    context = server._context
    context.settings.set(
        "phone_allowed_networks", "192.168.50.0/24, 10.1.1.0/28", "admin"
    )
    code, page = get(base(server) + "/")
    assert code == 403
    assert "not allowed" in page

    code, page = get(f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}")
    assert code == 403

    code, page = post(f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}", "x")
    assert code == 403


def test_configured_networks_are_honoured(running):
    server, employee = running
    context = server._context
    context.settings.set("phone_allowed_networks", "127.0.0.1/32, 192.168.5.0/24", "admin")
    code, page = get(f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}")
    assert code == 200
    assert "Time in" in page


def test_loopback_passes_when_a_single_address_is_allowed(running):
    server, _employee = running
    server._context.settings.set("phone_allowed_networks", "127.0.0.1", "admin")
    code, page = get(base(server) + "/")
    assert code == 200


def test_unreadable_network_list_fails_open(running):
    # A hand-edited database could carry text the parsers refuse. The whole
    # service must not lock out because of one typo: the setting either
    # validates at save time, or the entry is ignored.
    server, employee = running
    context = server._context
    context.database.execute(
        "INSERT INTO settings (key, value, updated_at) "  # noqa: S608 - test fixture
        "VALUES ('phone_allowed_networks', 'banana', 'x') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    context.settings.refresh()
    code, page = get(f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}")
    assert code == 200
    assert "Time in" in page


def test_allowed_networks_setting_validates(context):
    message = context.settings.validate("phone_allowed_networks", "banana")
    assert "192.168.1.0/24" in message
    assert context.settings.validate("phone_allowed_networks", "") == ""
    assert context.settings.validate("phone_allowed_networks", "192.168.1.0/24") == ""
    assert (
        context.settings.validate("phone_allowed_networks", "192.168.1.0/24, 10.0.0.2")
        == ""
    )


# -- phone PIN ----------------------------------------------------------------
def pin_url(server, employee) -> str:
    return f"{base(server)}{CHECKIN_PATH_PREFIX}{employee.qr_token}"


def require_pins(context, employee=None, pin: str | None = "4321"):
    """Turn the PIN requirement on, optionally setting one employee's PIN."""
    if employee is not None and pin is not None:
        context.employees.set_phone_pin(employee, pin, admin_username="admin")
    context.settings.set("phone_require_pin", True, "admin")


def test_pin_page_hides_the_buttons(running):
    server, employee = running
    context = server._context
    require_pins(context, employee)
    code, page = get(pin_url(server, employee))
    assert code == 200
    assert "Enter your PIN" in page
    assert "Time in" not in page
    assert "name='nonce'" not in page   # no nonce escapes before the PIN


def test_employee_without_pin_is_told_what_to_do(running):
    server, employee = running
    context = server._context
    require_pins(context, pin=None)
    code, page = get(pin_url(server, employee))
    assert code == 200
    assert "PIN" in page
    assert "Enter your PIN" not in page
    assert "Time in" not in page


def test_setting_the_switch_off_restores_open_check_in(running):
    server, employee = running
    context = server._context
    require_pins(context, employee)
    context.settings.set("phone_require_pin", False, "admin")
    code, page = get(pin_url(server, employee))
    assert code == 200
    assert "Time in" in page


def test_wrong_pin_repeats_the_form(running):
    server, employee = running
    context = server._context
    require_pins(context, employee)
    url = pin_url(server, employee)
    code, body = post_fields(url, {"action": "pin", "pin": "9999"})
    assert code == 200
    assert "Wrong PIN" in body
    assert "Time in" not in body


def test_text_pins_are_refused_not_recorded(running):
    server, employee = running
    context = server._context
    require_pins(context, employee)
    url = pin_url(server, employee)
    code, body = post_fields(url, {"action": "pin", "pin": "abcd"})
    assert code == 200
    assert "Wrong PIN" in body
    assert context.attendance.record_for_today(employee) is None


def test_correct_pin_leads_to_a_recorded_time_in(running, frozen):
    server, employee = running
    context = server._context
    require_pins(context, employee)
    url = pin_url(server, employee)
    code, page = post_fields(url, {"action": "pin", "pin": "4321"})
    assert code == 200
    assert "Time in" in page
    code, body = post(url, nonce_from(page, "time_in"), "time_in")
    assert code == 200
    assert "TIME-IN RECORDED" in body
    assert context.attendance.record_for_today(employee) is not None


def test_buttons_stay_locked_while_the_pin_page_is_open(running):
    # A straight time_in post without a PIN-verified nonce is just an
    # unknown link: nothing is recorded.
    server, employee = running
    context = server._context
    require_pins(context, employee)
    url = pin_url(server, employee)
    code, _page = get(url)
    assert code == 200
    code, body = post(url, "not-a-real-nonce", "time_in")
    assert code == 404
    assert context.attendance.record_for_today(employee) is None


def test_repeated_wrong_pins_lock_the_employee_out(running, monkeypatch):
    import app.phone.server as phone_module

    phone_module.PIN_MAX_FAILURES = 3
    phone_module.PIN_THROTTLE_SECONDS = 10 * 60
    server, employee = running
    context = server._context
    require_pins(context, employee)
    url = pin_url(server, employee)
    for _ in range(3):
        code, body = post_fields(url, {"action": "pin", "pin": "1111"})
        assert code == 200, body
    code, body = post_fields(url, {"action": "pin", "pin": "4321"})
    assert code == 429
    assert "Too many wrong PIN attempts" in body
    # The correct PIN cannot ride through a lockout either.
    code, page = get(url)
    assert code == 429
    assert "Enter your PIN" not in page


def test_wrong_pin_attempts_land_in_the_scan_log(running):
    server, employee = running
    context = server._context
    require_pins(context, employee)
    post_fields(pin_url(server, employee), {"action": "pin", "pin": "8888"})
    rows = context.database.query(
        "SELECT kind, accepted FROM scan_events WHERE kind = 'phone_pin_failed'"
    )
    assert rows and rows[0]["accepted"] == 0
