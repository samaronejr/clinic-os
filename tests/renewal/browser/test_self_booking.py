"""Real invitation redemption and patient/staff booking through clinic_app."""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import psycopg
import pytest
from playwright.sync_api import expect

from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import new_access_code
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    go_back_settled,
    goto_settled,
    reload_settled,
    settle_service_worker,
)
from renewal.browser._page_wait import evaluate_all_js, evaluate_js
from renewal.browser._protected import encrypt
from renewal.browser.engines import full_page_screenshot
from renewal.browser.test_availability import _sign_in_receptionist, availability_staff
from renewal.browser.test_patient_access import _redeem

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Locator, Page, Route

__all__ = ("availability_staff",)
PATH = "/patient/appointments/"


def _seed(
    staff: dict[str, str],
    day: str,
    *,
    name: str = "Paciente Sintético Agendamento",
    start_hour_utc: int = 11,
) -> dict[str, str]:
    data = {
        key: str(uuid4()) for key in ("patient", "enrollment", "grant", "availability")
    }
    data["code"] = new_access_code()
    data["day"] = day
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patient "
            "(id,organization_id,full_name,birth_date,created_at) "
            "VALUES (%s,%s,%s,%s,now())",
            [
                data["patient"],
                staff["organization"],
                encrypt(
                    conn,
                    "intake.patient.full_name",
                    name.encode(),
                ),
                encrypt(conn, "intake.patient.birth_date", b"1990-01-01"),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientclinicenrollment "
            "(id,organization_id,clinic_id,patient_id,idempotency_key,"
            "create_fingerprint,created_at) VALUES (%s,%s,%s,%s,%s,%s,now())",
            [
                data["enrollment"],
                staff["organization"],
                staff["clinic_a"],
                data["patient"],
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientaccessgrant "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,issued_by_id,"
            "issued_by_label,secret_hash,operations,expires_at,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'Synthetic',%s,"
            "ARRAY['enrollment_view','booking'],now()+interval '24 hours',now())",
            [
                data["grant"],
                staff["organization"],
                staff["clinic_a"],
                data["patient"],
                data["enrollment"],
                staff["receptionist_id"],
                hashlib.sha256(data["code"].encode()).digest(),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.scheduling_availabilityblock "
            "(id,organization_id,clinic_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now())",
            [
                data["availability"],
                staff["organization"],
                staff["clinic_a"],
                staff["physician_a_id"],
                f"{day} {start_hour_utc:02d}:00+00",
                day + " 15:00+00",
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
    return data


def _capture(page: Page, root: Path, state: str, width: int) -> None:
    folder = root / "self-booking"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}-{width}.png")
    assert evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth")


def _end_pause(page: Page) -> None:
    """Let the buttons that write take a tap, as they do soon after a page opens.

    Playwright's own retries need a page timer, which a page without JavaScript
    lacks in Chromium and WebKit: a click on a paused button never ends there.
    """
    page.evaluate(
        """() => {
      for (const animation of document.getAnimations())
        if (animation.animationName === 'portal-visit-settle') animation.finish();
    }"""
    )


def _choose_day(page: Page, day: str) -> None:
    page.locator("#booking-day").fill(day)
    click_to_navigate(page.get_by_role("button", name="Ver horários"))
    _end_pause(page)


def _choose_time(page: Page, time: str) -> None:
    _end_pause(page)
    click_to_navigate(page.get_by_role("button", name=time))
    if page.locator("[data-confirm]").count():
        _confirm(page)


def _confirm(page: Page) -> None:
    _end_pause(page)
    click_to_navigate(page.get_by_role("button", name="Confirmar", exact=True))


def _expect_result(page: Page, text: str) -> None:
    answer = page.locator("[data-booking-result]")
    expect(answer).to_be_focused()
    expect(answer).to_contain_text(text)
    expect(page.get_by_role("alert")).to_have_count(0)


def _review_details(page: Page, *details: str) -> None:
    for detail in details:
        expect(page.locator("[data-review]")).to_contain_text(detail)


def _repeat_answer(page: Page, *, lost: bool) -> None:
    """Deliver a double press or lose the first redirect after the real commit."""
    _end_pause(page)
    confirm = page.locator("[data-confirm]")
    if not lost:
        confirm.scroll_into_view_if_needed()
        box = confirm.bounding_box()
        assert box is not None
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        # The second submission can abort the first navigation. Await the
        # surviving redirect's GET, not whichever navigation started first.
        url = page.url
        settle_service_worker(page)
        with page.expect_response(
            lambda response: (
                response.url == url
                and response.request.is_navigation_request()
                and response.request.method == "GET"
                and response.status == 200
            )
        ):
            page.touchscreen.tap(x, y)
            page.touchscreen.tap(x, y)
        expect(page.locator("[data-booking-result]")).to_be_focused()
        settle_service_worker(page)
        return

    def drop_redirect(route: Route) -> None:
        response = route.fetch(max_redirects=0)
        assert response.status == 303
        # A 204 leaves the old question in the browser, without the result.
        route.fulfill(status=204, body="")
        # Firefox does not emit a response event for that empty navigation.
        page.evaluate("console.debug('confirmation-redirect-dropped')")

    page.route(page.url, drop_redirect, times=1)
    with page.expect_console_message(
        lambda message: message.text == "confirmation-redirect-dropped"
    ):
        confirm.tap()
    expect(confirm).to_be_visible()
    with expect_document(page):
        confirm.tap()


def _refuse_closed(page: Page, url: str, answer: dict[str, str]) -> None:
    """Resend the old question, not the current list's new booking key."""
    response = page.request.post(url, form={**answer})
    assert response.status == 409
    text = response.text()
    assert "A consulta mudou" in text
    assert "Consulta marcada" not in text
    assert "data-slot" in text
    assert answer["idempotency_key"] not in text


@pytest.mark.parametrize(
    "scenario",
    [(True, False), (False, False), (True, True), (False, True)],
    ids=["double", "double-native", "lost", "lost-native"],
)
def test_phone_confirms_each_change(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    scenario: tuple[bool, bool],
) -> None:
    scripted, lost = scenario
    staff = availability_staff
    day = f"2035-09-{3 + 2 * lost + scripted:02d}"
    data = _seed(staff, day)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 375, "height": 812},
        java_script_enabled=scripted,
        has_touch=True,
        service_workers="block",
        timezone_id="Asia/Tokyo",
    )
    page = context.new_page()
    try:
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        goto_settled(page, renewal_base_url + PATH)
        _choose_day(page, day)
        click_to_navigate(page.locator("[data-slot] button").first)
        assert not _kept(staff, data)
        _review_details(page, staff["physician_a"], "08:00", "Consulta geral")
        _capture(page, renewal_artifact_root, f"review-{scripted}-{lost}", 375)
        click_to_navigate(page.get_by_role("button", name="Voltar aos horários"))
        assert not _kept(staff, data)
        click_to_navigate(page.locator("[data-slot] button").first)
        booking = _body(page.locator("[data-review] form").first)
        _repeat_answer(page, lost=lost)
        _expect_result(page, "Consulta marcada")
        visit = page.locator("[data-appointment]")
        expect(visit).to_contain_text(staff["physician_a"])
        (original,) = _kept(staff, data)
        assert original[2] == "scheduled"
        reload_settled(page)
        expect(page.locator("[data-booking-result]")).to_have_count(0)
        click_to_navigate(visit.get_by_role("button", name="Escolher novo horário"))
        expect(page.locator("#booking-day")).to_have_value(day)
        click_to_navigate(page.locator("[data-slot] button").nth(2))
        _review_details(page, "08:00", "09:00")
        assert _kept(staff, data) == [original]
        _repeat_answer(page, lost=lost)
        _expect_result(page, "Consulta remarcada")
        (moved,) = _kept(staff, data)
        assert moved[:3] == original[:3]
        assert moved[3] != original[3]
        click_to_navigate(visit.get_by_role("button", name="Cancelar consulta"))
        _review_details(page, "09:00")
        assert _kept(staff, data) == [moved]
        _repeat_answer(page, lost=lost)
        _expect_result(page, "Consulta cancelada")
        _check_closed(page, staff, data, booking, moved)
    finally:
        context.close()


def _check_closed(
    page: Page,
    staff: dict[str, str],
    data: dict[str, str],
    booking: dict[str, str],
    moved: tuple[object, ...],
) -> None:
    assert moved[4] == 2
    closed = [(*moved[:2], "cancelled", moved[3], 3)]
    assert _kept(staff, data) == closed
    _refuse_closed(page, page.url, booking)
    assert _kept(staff, data) == closed


def _body(slot: Locator) -> dict[str, str]:
    return cast(
        "dict[str, str]",
        slot.evaluate("form => Object.fromEntries(new FormData(form))"),
    )


def _post(page: Page, body: dict[str, str]) -> int:
    return int(
        page.evaluate(
            """async body => {
      const r = await fetch('/patient/appointments/', {method:'POST',
        body:new URLSearchParams(body)});
      const html = await r.text();
      document.open(); document.write(html); document.close();
      return r.status;
    }""",
            body,
        )
    )


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_patient_journey(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff = availability_staff
    day = {1280: "2035-06-02", 768: "2035-06-03", 375: "2035-06-04"}[width]
    data = _seed(staff, day)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": width, "height": 900},
        reduced_motion="reduce",
    )
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        page.get_by_role("link", name="Suas consultas").click()
        _capture(page, renewal_artifact_root, "empty", width)
        _choose_day(page, day)
        expect(page.locator("[data-slot]")).to_have_count(8)
        _capture(page, renewal_artifact_root, "eligible", width)
        page.locator("[data-slot] button").first.focus()
        with expect_document(page):
            page.keyboard.press("Enter")
        body = _body(page.locator("[data-review] form").first)
        page.locator("[data-confirm]").focus()
        with expect_document(page):
            page.keyboard.press("Enter")
        expect(page.locator("[data-appointment]")).to_have_count(1)
        expect(page.locator("[data-visit-state]")).to_have_text("Agendada")
        _capture(page, renewal_artifact_root, "booked", width)
        assert _post(page, body) == 200
        expect(page.locator("[data-appointment]")).to_have_count(1)
        _capture(page, renewal_artifact_root, "repeat-safe", width)
        _choose_day(page, day)
        click_to_navigate(page.get_by_role("button", name="Escolher novo horário"))
        expect(page.locator('[name="action"][value="reschedule"]')).to_have_count(8)
        click_to_navigate(page.locator("[data-slot] button").nth(2))
        _confirm(page)
        expect(page.locator("[data-appointment]")).to_have_count(1)
        _capture(page, renewal_artifact_root, "rescheduled", width)
        click_to_navigate(page.get_by_role("button", name="Cancelar consulta"))
        _confirm(page)
        expect(page.locator('[data-status="cancelled"]')).to_have_count(1)
        expect(page.locator("[data-visit-state]")).to_have_text("Cancelada")
        _capture(page, renewal_artifact_root, "cancelled", width)
        _failure_journey(page, renewal_artifact_root, staff, data)
        page.set_viewport_size({"width": 320, "height": 900})
        page.emulate_media(forced_colors="active", reduced_motion="reduce")
        _capture(page, renewal_artifact_root, "reflow-forced-colors", width)
        assert not errors
        (
            renewal_artifact_root
            / "self-booking"
            / f"accessibility-console-{width}.json"
        ).write_text(
            json.dumps(
                {
                    "page_errors": errors,
                    "keyboard_submission": True,
                    "clinic_timezone": "America/Sao_Paulo",
                    "browser_timezone": "Asia/Tokyo",
                    "reflow_320": True,
                    "forced_colors": True,
                    "reduced_motion": True,
                }
            )
        )
    finally:
        context.close()


def _failure_journey(
    page: Page, root: Path, staff: dict[str, str], data: dict[str, str]
) -> None:
    width = page.viewport_size["width"] if page.viewport_size else 1280
    _choose_day(page, data["day"])
    tampered = {
        **_body(page.locator("[data-slot]").first),
        "action": "book",
        "enrollment_id": str(uuid4()),
        "practitioner_id": staff["physician_b_id"],
    }
    url = page.url
    assert _post(page, tampered) == 403
    _capture(page, root, "scope-denied", width)
    goto_settled(page, url)
    stale = {**_body(page.locator("[data-slot]").first), "action": "book"}
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        conn.execute(
            "UPDATE clinic_app.scheduling_availabilityblock "
            "SET retired_at=now() WHERE id=%s",
            [data["availability"]],
        )
    assert _post(page, stale) == 409
    expect(page.get_by_role("alert")).to_be_visible()
    _capture(page, root, "stale-slot", width)


def _prepare_staff(
    manager: Page, base_url: str, staff: dict[str, str], data: dict[str, str]
) -> dict[str, str]:
    _sign_in_receptionist(manager, base_url, staff)
    goto_settled(manager, f"{base_url}/intake/clinics/{staff['clinic_a']}/patients/")
    manager.locator("#id_q").fill("Paciente Sintético Agendamento")
    with manager.expect_response(lambda response: response.request.method == "POST"):
        manager.locator("#patient-search-form button[type=submit]").click()
    row = manager.locator("tr").filter(
        has=manager.locator(f'input[value="{data["enrollment"]}"]')
    )
    click_to_navigate(row.get_by_role("button", name="Agendar consulta"))
    manager.locator("#id_practitioner").select_option(staff["physician_a_id"])
    manager.locator("#id_start_local").fill(data["day"] + "T08:00")
    manager.locator("#id_end_local").fill(data["day"] + "T08:30")
    return cast(
        "dict[str, str]",
        manager.locator("#scheduling-booking form").evaluate(
            "form => Object.fromEntries(new FormData(form))"
        ),
    )


def _review_at_eight(patient: Page) -> dict[str, str]:
    slot = patient.locator("[data-slot]").filter(
        has=patient.get_by_text("08:00\N{EN DASH}08:30", exact=True)
    )
    expect(slot).to_have_count(1)
    click_to_navigate(slot.get_by_role("button"))
    return _body(patient.locator("[data-review] form").first)


def test_staff_patient_race(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    # Keep a real earlier slot available: choosing the first form must not
    # silently turn this race into two valid bookings at different times.
    data = _seed(staff, "2035-06-05", start_hour_utc=10)
    browser = renewal_page.context.browser
    assert browser is not None
    # Routed requests: WebKit's route() misses service-worker-controlled
    # pages (engines.py, Request interception).
    patient_context = browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}, service_workers="block"
    )
    staff_context = browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}, service_workers="block"
    )
    patient = patient_context.new_page()
    manager = staff_context.new_page()
    try:
        _redeem(patient, renewal_base_url, staff["clinic_a"], data["code"])
        goto_settled(patient, renewal_base_url + PATH + "?day=" + data["day"])
        patient_body = _review_at_eight(patient)
        staff_body = _prepare_staff(manager, renewal_base_url, staff, data)
        booking_url = (
            f"{renewal_base_url}/scheduling/clinics/"
            f"{staff['clinic_a']}/appointments/new/"
        )
        held: list[Route] = []

        def hold_submit(route: Route) -> None:
            if route.request.method == "POST":
                held.append(route)
                route.request.frame.evaluate("console.debug('booking-submit-held')")
            else:
                route.continue_()

        patient.route("**/patient/appointments/", hold_submit)
        manager.route("**/appointments/new/", hold_submit)
        launch = """([url, body]) => { window.bookingResult = fetch(url, {
          method:'POST',body:new URLSearchParams(body)})
          .then(async r => ({status:r.status,html:await r.text()})); }"""
        with patient.expect_console_message(
            predicate=lambda message: message.text == "booking-submit-held"
        ):
            patient.evaluate(launch, [renewal_base_url + PATH, patient_body])
        with manager.expect_console_message(
            predicate=lambda message: message.text == "booking-submit-held"
        ):
            manager.evaluate(launch, [booking_url, staff_body])
        assert len(held) == 2
        for route in held:
            route.continue_()
        # Redirected requests are not part of the submit barrier.
        patient.unroute("**/patient/appointments/")
        manager.unroute("**/appointments/new/")
        patient_result = patient.evaluate("window.bookingResult")
        manager_result = manager.evaluate("window.bookingResult")
        assert patient_result["status"] in {200, 409}
        assert manager_result["status"] == 200
        patient.set_content(patient_result["html"])
        manager.set_content(manager_result["html"])
        _capture(patient, renewal_artifact_root, "race-patient", 1280)
        _capture(manager, renewal_artifact_root, "race-staff", 1280)
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant', %s, true)",
                [staff["organization"]],
            )
            assert conn.execute(
                "SELECT count(*) FROM clinic_app.scheduling_appointment "
                "WHERE patient_id=%s AND status='scheduled'",
                [data["patient"]],
            ).fetchone() == (1,)
        (renewal_artifact_root / "self-booking" / "race.json").write_text(
            json.dumps(
                {
                    "barrier_requests": 2,
                    "patient_status": patient_result["status"],
                    "staff_status": manager_result["status"],
                    "surviving_bookings": 1,
                }
            )
        )
    finally:
        patient_context.close()
        staff_context.close()


@pytest.mark.parametrize(
    "screen", [(width, zoom) for zoom in (1, 2) for width in (1280, 768, 375)]
)
def test_native_long_content_zoom(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    screen: tuple[int, int],
) -> None:
    width, zoom = screen
    staff = availability_staff
    index = [1280, 768, 375].index(width) + (zoom - 1) * 3
    day = f"2035-06-{10 + index:02d}"
    data = _seed(staff, day)
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "UPDATE clinic_app.identity_user SET username=%s WHERE id=%s",
            ["MedicoSintetico" * 10, staff["physician_a_id"]],
        )
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        java_script_enabled=False,
        viewport={"width": width // zoom, "height": 900 // zoom},
        device_scale_factor=zoom,
    )
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda message: (
            errors.append(message.text) if message.type == "error" else None
        ),
    )
    try:
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        page.get_by_role("link", name="Suas consultas").click()
        _choose_day(page, day)
        _capture(page, renewal_artifact_root, f"native-long-zoom-{zoom}", width)
        page.locator("[data-slot] button").first.focus()
        with expect_document(page):
            page.keyboard.press("Enter")
        _confirm(page)
        expect(page.locator('[data-status="scheduled"]')).to_have_count(1)
        _capture(page, renewal_artifact_root, f"native-booked-zoom-{zoom}", width)
        assert not errors
        (
            renewal_artifact_root / "self-booking" / f"native-zoom-{zoom}-{width}.json"
        ).write_text(
            json.dumps(
                {
                    "errors": errors,
                    "javascript_enabled": False,
                    "keyboard_submission": True,
                    "device_scale_factor": zoom,
                    "css_width": width // zoom,
                    "overflow": False,
                }
            )
        )
    finally:
        context.close()
        # The staff fixture serves the whole session: give the login back.
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "UPDATE clinic_app.identity_user SET username=%s WHERE id=%s",
                [staff["physician_a"], staff["physician_a_id"]],
            )


def _open_window(
    staff: dict[str, str], physician: str, day: str, start: str, end: str
) -> None:
    """Offer one physician's time, in clinic time (UTC-3)."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.scheduling_availabilityblock "
            "(id,organization_id,clinic_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now())",
            [
                uuid4(),
                staff["organization"],
                staff["clinic_a"],
                staff[physician],
                f"{day} {start}-03",
                f"{day} {end}-03",
                uuid4(),
                secrets.token_bytes(32),
            ],
        )


# What the thumb finds, and how far the act that cannot be undone stands from it.
ACTIONS_JS = """buttons => buttons.map(b => {
  const {left, top, right, bottom, width, height} = b.getBoundingClientRect();
  return {left, top: top + scrollY, right, bottom: bottom + scrollY, width, height};
})"""


@pytest.mark.parametrize("font", ["standard", "fallback"])
def test_thirty_times_are_short_and_each_says_its_professional(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    font: str,
) -> None:
    staff = availability_staff
    day = {"standard": "2035-06-20", "fallback": "2035-06-21"}[font]
    data = _seed(staff, day)
    _open_window(staff, "physician_b_id", day, "08:00", "17:00")
    _open_window(staff, "physician_long_id", day, "22:00", "23:59")
    browser = renewal_page.context.browser
    assert browser is not None
    # Routed requests: WebKit's route() misses service-worker-controlled pages.
    context = browser.new_context(
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": 390, "height": 844},
        reduced_motion="reduce",
        service_workers="block",
    )
    page = context.new_page()
    try:
        if font == "fallback":
            page.route("**/*.woff2", lambda route: route.abort())
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        goto_settled(page, renewal_base_url + PATH + "?day=" + day)
        times = page.locator("[data-slot] button")
        expect(times).to_have_count(29)
        _capture(page, renewal_artifact_root, f"thirty-{font}", 390)
        assert evaluate_js(page, "document.documentElement.scrollHeight") <= 2400
        assert all(
            min(box["width"], box["height"]) >= 44
            for box in evaluate_all_js(times, ACTIONS_JS)
        )
        # The same time twice: the names keep the two professionals apart.
        for physician in ("physician_a", "physician_b"):
            same = page.get_by_role(
                "button", name=f"08:00\N{EN DASH}08:30 {staff[physician]}", exact=True
            )
            expect(same).to_have_count(1)
            assert same.inner_text().split()[0] == "08:00"
        assert_reflows(page)
        assert_work_starts(page, budget=316)
        for width, height in ((375, 812), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            control = page.locator("#booking-day").bounding_box()
            assert control is not None
            assert control["y"] <= 316, (width, font, control)
        # A late visit keeps the clinic's day on a device that is a day ahead.
        late = page.get_by_role("button", name="23:00\N{EN DASH}23:30")
        click_to_navigate(late)
        _confirm(page)
        goto_settled(page, renewal_base_url + PATH)
        visit = page.locator("[data-appointment]")
        when = visit.get_by_role("heading")
        expect(when).to_contain_text(f"{int(day[-2:])} de junho de 2035")
        expect(when).to_contain_text("23:00\N{EN DASH}23:30")
        assert_work_starts(page, budget=316)
        assert_reflows(page)
        for width, height in ((375, 812), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            move, cancel = evaluate_all_js(visit.get_by_role("button"), ACTIONS_JS)
            assert move["top"] <= 316, (width, font, move)
            assert cancel["top"] - move["bottom"] >= 16
            assert min(cancel["width"], cancel["height"]) >= 44
            assert cancel["width"] < move["width"]
        assert_seen(visit.get_by_text("não pode ser desfeito"))
        _capture(page, renewal_artifact_root, f"late-visit-{font}", 390)
    finally:
        context.close()


def _expect_refusal_in_sight(page: Page, chosen: str) -> None:
    """The refusal has the focus and is in the window, above fresh times."""
    summary = page.get_by_role("alert")
    expect(summary).to_be_focused()
    words = " ".join(assert_seen(summary.locator("p")))
    assert "Este horário não está mais disponível." in words
    assert f"Você tinha escolhido {chosen}." in words
    assert evaluate_js(page, "scrollY") == 0
    expect(page.locator("[data-slot] button").first).to_be_in_viewport(ratio=1)
    taken = chosen.rpartition(" ")[2]
    expect(page.get_by_text(taken, exact=True)).to_have_count(0)


@pytest.mark.parametrize("scripted", [True, False])
def test_a_time_just_taken_is_refused_in_sight_and_a_move_stays_a_move(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    *,
    scripted: bool,
) -> None:
    staff = availability_staff
    day = "2035-06-22" if scripted else "2035-06-23"
    words = f"{'sexta' if scripted else 'sábado'}, {int(day[-2:])} de junho de 2035"
    first, second = _seed(staff, day), _seed(staff, day.replace("06", "08", 1))
    browser = renewal_page.context.browser
    assert browser is not None
    contexts = [
        browser.new_context(
            locale="pt-BR",
            timezone_id="Asia/Tokyo",
            viewport={"width": 375, "height": 812},
            reduced_motion="reduce",
            java_script_enabled=scripted,
        )
        for _ in range(2)
    ]
    slow, quick = [context.new_page() for context in contexts]
    try:
        for page, data in ((slow, first), (quick, second)):
            _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
            goto_settled(page, renewal_base_url + PATH)
            _choose_day(page, day)
        # A fragment in the address must not pull a refusal out of the window.
        slow.locator("[data-portal-help-link]").click()

        def take(time: str) -> None:
            goto_settled(quick, renewal_base_url + PATH + "?day=" + day)
            _choose_time(quick, time)

        def lose_at_confirmation(time: str) -> None:
            click_to_navigate(slow.get_by_role("button", name=time))
            expect(slow.locator("[data-review]")).to_contain_text(time)
            take(time)
            _confirm(slow)

        for time in ("08:00\N{EN DASH}08:30", "08:30\N{EN DASH}09:00"):
            lose_at_confirmation(time)
            _expect_refusal_in_sight(slow, f"{words}, {time}")
        _capture(slow, renewal_artifact_root, f"taken-{scripted}", 375)
        _choose_time(slow, "09:00\N{EN DASH}09:30")
        expect(slow.locator('[data-status="scheduled"]')).to_have_count(1)

        click_to_navigate(slow.get_by_role("button", name="Escolher novo horário"))
        _choose_day(slow, day)
        if scripted:
            assert_work_starts(slow, budget=316)
        for time in ("10:00\N{EN DASH}10:30", "10:30\N{EN DASH}11:00"):
            lose_at_confirmation(time)
            _expect_refusal_in_sight(slow, f"{words}, {time}")
            expect(slow.locator('[data-slot] [value="book"]')).to_have_count(0)
        _capture(slow, renewal_artifact_root, f"taken-move-{scripted}", 375)
        _choose_time(slow, "11:00\N{EN DASH}11:30")
        visit = slow.locator("[data-appointment]")
        expect(visit).to_have_count(1)
        expect(visit).to_have_attribute("data-status", "scheduled")
        expect(visit.get_by_role("heading")).to_contain_text("11:00\N{EN DASH}11:30")
    finally:
        for context in contexts:
            context.close()


# Hold a page at the moment it opened, however long the test takes to look, and
# say how a tap ended: it found no control, or the page it asked for has loaded.
HOLD_ANIMATIONS_JS = """addEventListener('animationstart', event => {
  for (const animation of event.target.getAnimations()) animation.pause();
}, true);
addEventListener('load', () => console.debug('page-opened'));
addEventListener('click', event => {
  if (!event.target.closest('a, button')) console.debug('tap-found-nothing');
}, true);"""
MOMENT_JS = """(button, moment) => {
  for (const animation of button.getAnimations()) {
    animation.pause();
    animation.currentTime = moment;
  }
}"""
UNDER_A_FINGER_JS = """button => {
  const {left, top, width, height} = button.getBoundingClientRect();
  const hit = document.elementFromPoint(left + width / 2, top + height / 2);
  return button.contains(hit);
}"""


def test_a_double_tap_or_back_books_once_and_cancels_nothing(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    day = "2035-06-24"
    data = _seed(staff, day)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR", viewport={"width": 375, "height": 812}, reduced_motion="reduce"
    )
    page = context.new_page()
    try:
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        page.add_init_script(HOLD_ANIMATIONS_JS)
        goto_settled(page, renewal_base_url + PATH + "?day=" + day)
        time = page.get_by_role("button", name="09:00\N{EN DASH}09:30")
        _end_pause(page)
        with expect_document(page):
            time.dblclick()
        assert not _kept(staff, data)
        confirm = page.locator("[data-confirm]")
        assert not confirm.evaluate(UNDER_A_FINGER_JS)
        _end_pause(page)
        assert confirm.evaluate(UNDER_A_FINGER_JS)
        with expect_document(page):
            confirm.dblclick()
        expect(page.locator("[data-appointment]")).to_have_count(1)
        expect(page.locator('[data-status="scheduled"]')).to_have_count(1)
        # Cancellation now opens a question; only its answer needs the pause.
        cancel = page.get_by_role("button", name="Cancelar consulta")
        cancel.scroll_into_view_if_needed()
        assert cancel.evaluate(UNDER_A_FINGER_JS)
        click_to_navigate(cancel)
        assert not confirm.evaluate(UNDER_A_FINGER_JS)
        go_back_settled(page)
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant', %s, true)",
                [staff["organization"]],
            )
            assert conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE status='scheduled') "
                "FROM clinic_app.scheduling_appointment WHERE patient_id=%s",
                [data["patient"]],
            ).fetchone() == (1, 1)
        _capture(page, renewal_artifact_root, "double-tap", 375)
    finally:
        context.close()


def _offer(staff: dict[str, str], data: dict[str, str], start: str, end: str) -> None:
    """Offer the patient one opening, in clinic time (UTC-3)."""
    window = [f"{data['day']} {start}-03", f"{data['day']} {end}-03"]
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        entry = conn.execute(
            "INSERT INTO clinic_app.scheduling_waitlistentry "
            "(organization_id,clinic_id,patient_id,enrollment_id,practitioner_id,"
            "practitioner_label,start_at,end_at,state,created_at) "
            "VALUES (%s,%s,%s,%s,%s,'Synthetic',%s,%s,'offered',now()) RETURNING id",
            [
                staff["organization"],
                staff["clinic_a"],
                data["patient"],
                data["enrollment"],
                staff["physician_a_id"],
                *window,
            ],
        ).fetchone()
        assert entry is not None
        conn.execute(
            "INSERT INTO clinic_app.scheduling_waitlistoffer "
            "(id,organization_id,clinic_id,entry_id,practitioner_id,start_at,end_at,"
            "expires_at,state,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,now()+interval '30 minutes','pending',now())",
            [
                uuid4(),
                staff["organization"],
                staff["clinic_a"],
                entry[0],
                staff["physician_a_id"],
                *window,
            ],
        )


def _kept(staff: dict[str, str], data: dict[str, str]) -> list[tuple[object, ...]]:
    """Read what the patient has: every visit and every offer, with its state."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        return conn.execute(
            "SELECT 'visit', id::text, status, start_at, revision "
            "FROM clinic_app.scheduling_appointment WHERE patient_id=%s "
            "UNION ALL SELECT 'offer', o.id::text, o.state, o.start_at, NULL "
            "FROM clinic_app.scheduling_waitlistoffer o "
            "JOIN clinic_app.scheduling_waitlistentry e ON e.id=o.entry_id "
            "WHERE e.patient_id=%s ORDER BY 1, 2",
            [data["patient"], data["patient"]],
        ).fetchall()


def _tap_to_open(control: Locator) -> None:
    """Tap a control of a page that has been open for a while."""
    page = control.page
    _end_pause(page)
    with (
        page.expect_console_message(lambda message: message.text == "page-opened"),
        expect_document(page),
    ):
        control.tap()


def _book_in_another_tab(page: Page, time: str) -> None:
    other = page.context.new_page()
    goto_settled(other, page.url)
    click_to_navigate(other.get_by_role("button", name=time))
    _confirm(other)
    other.close()


def _tap_after(control: Locator, gap: int) -> None:
    """Tap where a control stands, ``gap`` ms after its page opened.

    The pair of taps is never closer: the first one had to be answered.
    """
    page = control.page
    control.scroll_into_view_if_needed()
    control.evaluate(MOMENT_JS, gap)
    box = control.bounding_box()
    assert box is not None
    with page.expect_console_message(
        lambda message: message.text in {"tap-found-nothing", "page-opened"}
    ):
        page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def _kept_after_tap(
    page: Page, staff: dict[str, str], data: dict[str, str], gap: int, name: str
) -> None:
    before = _kept(staff, data)
    _tap_after(page.get_by_role("button", name=name).first, gap)
    assert _kept(staff, data) == before, name


@pytest.mark.parametrize("gap", [300, 500, 800])
def test_the_second_tap_changes_nothing_on_the_page_the_first_one_opened(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    gap: int,
) -> None:
    staff = availability_staff
    data = _seed(staff, {300: "2035-06-25", 500: "2035-06-26", 800: "2035-06-27"}[gap])
    for start, end in (("11:00", "11:30"), ("11:30", "12:00")):
        _offer(staff, data, start, end)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 375, "height": 812},
        reduced_motion="reduce",
        has_touch=True,
    )
    page = context.new_page()
    chosen_day = renewal_base_url + PATH + "?day=" + data["day"]

    def button(name: str) -> Locator:
        return page.get_by_role("button", name=name).first

    def second_tap(name: str) -> None:
        _kept_after_tap(page, staff, data, gap, name)

    def opens_review(name: str) -> None:
        second_tap(name)
        second_tap("Confirmar")

    try:
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        page.add_init_script(HOLD_ANIMATIONS_JS)
        goto_settled(page, renewal_base_url + PATH)
        page.locator("#booking-day").fill(data["day"])
        _tap_to_open(button("Ver horários"))
        opens_review("09:00\N{EN DASH}09:30")
        _tap_to_open(button("Confirmar"))
        opens_review("Cancelar consulta")

        goto_settled(page, chosen_day)
        _tap_to_open(button("Escolher novo horário"))
        expect(page.locator('[value="reschedule"]')).not_to_have_count(0)
        opens_review("10:00\N{EN DASH}10:30")
        _tap_to_open(button("Voltar aos horários"))
        _tap_to_open(page.get_by_role("link", name="Manter o horário atual"))
        opens_review("Cancelar consulta")

        goto_settled(page, renewal_base_url + "/patient/")
        _tap_to_open(page.locator(f'a[href="{PATH}"]').first)
        opens_review("Cancelar consulta")

        # Another tab takes the time that this page still shows.
        goto_settled(page, chosen_day)
        _book_in_another_tab(page, "10:00\N{EN DASH}10:30")
        _tap_to_open(button("10:00\N{EN DASH}10:30"))
        expect(page.get_by_role("alert")).to_be_focused()
        opens_review("08:00\N{EN DASH}08:30")
        goto_settled(page, chosen_day)
        _tap_to_open(page.get_by_role("link", name="Suas ofertas de horário"))
        second_tap("Aceitar e agendar")
        second_tap("Recusar oferta")
        _tap_to_open(button("Aceitar e agendar"))
        expect(page.locator('[data-state="accepted"]')).to_have_count(1)
        second_tap("Aceitar e agendar")
        # Once the pause is over the same tap answers the offer.
        _tap_to_open(button("Aceitar e agendar"))
        expect(page.locator('[data-state="accepted"]')).to_have_count(2)
    finally:
        context.close()
