"""Todo 62: branded native booking, selector privacy and optionality."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from playwright.sync_api import expect

from renewal.browser import a11y_support
from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
)
from renewal.browser.engines import full_page_screenshot
from renewal.browser.test_availability import availability_staff
from renewal.browser.test_self_booking import (
    HOLD_ANIMATIONS_JS,
    UNDER_A_FINGER_JS,
    _body,
    _confirm,
    _end_pause,
    _expect_result,
    _kept,
    _refuse_closed,
    _repeat_answer,
    _seed,
)

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Page

__all__ = ("availability_staff",)
PATH = "/book/"
CODE = f"synthetic-public-booking-{uuid4().hex[:8]}"
FIRST_TIME = "08:00\N{EN DASH}08:30"


@pytest.fixture(scope="session", autouse=True)
def booking_profile(availability_staff: dict[str, str]) -> dict[str, str]:
    """Publish factual clinic content with a canonical manager role."""
    staff = availability_staff
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.identity_userclinicrole"
            "(id,user_id,organization_id,clinic_id,role,workflow_bundle_version)"
            " VALUES(%s,%s,%s,%s,'clinic_manager',1)",
            [
                str(uuid4()),
                staff["receptionist_id"],
                staff["organization"],
                staff["clinic_a"],
            ],
        )
        conn.execute(
            "SELECT set_config('app.current_user_id',%s,true)",
            [staff["receptionist_id"]],
        )
        conn.execute(
            "INSERT INTO clinic_app.crm_publicbookingprofile"
            "(id,organization_id,clinic_id,code,description,active,created_at)"
            " VALUES(%s,%s,%s,%s,%s,true,now())",
            [
                str(uuid4()),
                staff["organization"],
                staff["clinic_a"],
                CODE,
                "Agendamento de consultas pelo portal da clinica, "
                "com acesso verificado.",
            ],
        )
    return staff


def _select(page: Page, base_url: str) -> None:
    goto_settled(page, base_url + PATH)
    page.locator("#clinic-code").fill(CODE)
    click_to_navigate(page.get_by_role("button", name="Ver página da clínica"))
    assert page.url == base_url + PATH


def _capture(page: Page, root: Path, name: str) -> str:
    folder = root / "public-booking"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{name}.png"
    full_page_screenshot(page, path)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert (
        page.locator("a[href*='?'], a[href*='synthetic-public-booking']").count() == 0
    )
    return f"public-booking/{path.name}"


@pytest.mark.parametrize("scene", [(1280, 1), (375, 1), (640, 2), (320, 4)])
def test_public_desktop_mobile_keyboard_and_reflow(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    browser_report: dict[str, object],
    scene: tuple[int, int],
) -> None:
    """Review the factual public surface at desktop, mobile and both zoom scenes."""
    width, scale = scene
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        viewport={"width": width, "height": 900},
        device_scale_factor=scale,
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        reduced_motion="reduce",
    )
    try:
        page = context.new_page()
        goto_settled(page, renewal_base_url + PATH)
        a11y_support.check_page(
            page,
            renewal_base_url,
            renewal_artifact_root,
            f"public-booking-select-{width}-{scale}",
        )
        page.keyboard.press("Tab")
        expect(page.locator(".skip-link")).to_be_focused()
        expect(page.locator("#booking-main")).to_be_visible()
        page.locator("#clinic-code").focus()
        assert page.locator("#clinic-code").evaluate(
            "e => getComputedStyle(e).outlineStyle !== 'none'"
        )
        page.locator("#clinic-code").fill(CODE)
        page.keyboard.press("Tab")
        expect(page.get_by_role("button", name="Ver página da clínica")).to_be_focused()
        with expect_document(page):
            page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Agende sua consulta")).to_be_visible()
        expect(
            page.get_by_role("link", name="Verificar acesso do paciente")
        ).to_be_visible()
        assert page.locator("[name=slot]").count() == 0
        targets = page.locator("button, .button, input, .entry-access")
        for index in range(targets.count()):
            box = targets.nth(index).bounding_box()
            if box:
                assert box["height"] >= 44
        screenshot = _capture(
            page, renewal_artifact_root, f"brand-{width}-scale-{scale}"
        )
        axe = a11y_support.check_page(
            page,
            renewal_base_url,
            renewal_artifact_root,
            f"public-booking-{width}-{scale}",
        )
        checks = browser_report["checks"]
        assert isinstance(checks, list)
        checks.append(
            {
                "scenario": "public-clinic",
                "width": width,
                "scale": scale,
                "capture_path": screenshot,
                "axe": axe,
                "keyboard": True,
                "no_url_selectors": True,
                "synthetic": True,
            }
        )
    finally:
        context.close()


def test_native_patient_booking_reuses_existing_service(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    browser_report: dict[str, object],
    booking_profile: dict[str, str],
) -> None:
    """Book without JavaScript and with every selector confined to POST bodies."""
    data = _seed(booking_profile, "2031-08-12")
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        java_script_enabled=False,
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": 1280, "height": 900},
    )
    try:
        page = context.new_page()
        _select(page, renewal_base_url)
        click_to_navigate(page.get_by_role("link", name="Verificar acesso do paciente"))
        page.locator("[name=code]").fill(data["code"])
        click_to_navigate(
            page.get_by_role("button", name="Verificar acesso do paciente")
        )
        goto_settled(page, renewal_base_url + PATH)
        page.locator("#booking-day").fill(data["day"])
        click_to_navigate(page.get_by_role("button", name="Ver horários disponíveis"))
        expect(page.locator("[data-slot]")).to_have_count(8)
        expect(page.get_by_role("heading", name="Horários de")).to_contain_text(
            "terça, 12 de agosto de 2031"
        )
        assert data["patient"] not in page.url
        assert data["enrollment"] not in page.url
        # A person reads "08:00"; the name says the whole range and with whom.
        chosen = page.get_by_role(
            "button", name=f"{FIRST_TIME} {booking_profile['physician_a']}", exact=True
        )
        assert chosen.inner_text().split()[0] == "08:00"
        _end_pause(page)
        click_to_navigate(chosen)
        expect(page.locator("[data-review]")).to_contain_text("08:00")
        again: dict[str, str | float | bool] = {
            **_body(page.locator("[data-review] form").first)
        }
        _confirm(page)
        expect(page.locator("[data-booking-result]")).to_contain_text(
            "Consulta marcada"
        )
        expect(page.locator("[data-booking-result]")).to_be_focused()
        assert page.url == renewal_base_url + PATH
        # What a reload, Back or a second tap sends: the same booking, not another.
        repeated = page.request.post(renewal_base_url + PATH, form=again)
        assert repeated.status == 200
        assert "Consulta marcada" in repeated.text()
        screenshot = _capture(page, renewal_artifact_root, "native-booked")
        with psycopg.connect(booking_profile["dsn"]) as conn:
            conn.execute("SET ROLE clinic_app")
            conn.execute(
                "SELECT set_config('app.current_tenant',%s,true)",
                [booking_profile["organization"]],
            )
            conn.execute(
                "SELECT set_config('app.current_user_id',%s,true)",
                [booking_profile["receptionist_id"]],
            )
            assert conn.execute(
                "SELECT count(*) FROM clinic_app.scheduling_appointment "
                "WHERE patient_id=%s",
                [data["patient"]],
            ).fetchone() == (1,)
        checks = browser_report["checks"]
        assert isinstance(checks, list)
        checks.append(
            {
                "scenario": "native-booked",
                "capture_path": screenshot,
                "runtime_role": "clinic_app",
                "synthetic": True,
            }
        )
    finally:
        context.close()


def _verified(page: Page, base_url: str, data: dict[str, str]) -> None:
    """Choose the clinic, redeem the invitation and ask for the seeded day."""
    _select(page, base_url)
    click_to_navigate(page.get_by_role("link", name="Verificar acesso do paciente"))
    page.locator("[name=code]").fill(data["code"])
    click_to_navigate(page.get_by_role("button", name="Verificar acesso do paciente"))
    page.locator("#booking-day").fill(data["day"])
    click_to_navigate(page.get_by_role("button", name="Ver horários disponíveis"))


@pytest.mark.parametrize("scripted", [True, False])
@pytest.mark.parametrize("lost", [False, True])
def test_public_answer_after_a_cancel(
    renewal_page: Page,
    renewal_base_url: str,
    booking_profile: dict[str, str],
    *,
    scripted: bool,
    lost: bool,
) -> None:
    data = _seed(booking_profile, f"2035-10-{3 + 2 * lost + scripted:02d}")
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        viewport={"width": 375, "height": 812},
        locale="pt-BR",
        has_touch=True,
        service_workers="block",
        java_script_enabled=scripted,
    )
    page = context.new_page()
    try:
        _verified(page, renewal_base_url, data)
        click_to_navigate(page.locator("[data-slot] button").first)
        answer = _body(page.locator("[data-review] form").first)
        assert not _kept(booking_profile, data)
        _repeat_answer(page, lost=lost)
        _expect_result(page, "Consulta marcada")
        (booked,) = _kept(booking_profile, data)
        assert booked[2] == "scheduled"
        assert booked[4] == 1
        goto_settled(page, renewal_base_url + "/patient/appointments/")
        click_to_navigate(page.get_by_role("button", name="Cancelar consulta"))
        _repeat_answer(page, lost=lost)
        _expect_result(page, "Consulta cancelada")
        closed = [(*booked[:2], "cancelled", booked[3], 2)]
        assert _kept(booking_profile, data) == closed
        _refuse_closed(page, renewal_base_url + PATH, answer)
        assert _kept(booking_profile, data) == closed
    finally:
        context.close()


@pytest.mark.parametrize("scripted", [True, False])
def test_a_refusal_keeps_the_fields_and_takes_the_focus_every_time(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    booking_profile: dict[str, str],
    *,
    scripted: bool,
) -> None:
    """Twice in a row, although the link to the field was followed in between."""
    day = "2031-08-13" if scripted else "2031-08-14"
    data = _seed(booking_profile, day)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 375, "height": 812},
        reduced_motion="reduce",
        java_script_enabled=scripted,
    )
    page = context.new_page()

    def refused(field: str, value: str) -> None:
        summary = page.get_by_role("alert")
        expect(summary).to_be_focused()
        assert_seen(summary)
        assert page.evaluate("scrollY") == 0
        control = page.locator(field)
        expect(control).to_have_value(value)
        summary.get_by_role("link").click()
        assert page.url.endswith(field)
        if field == "#booking-day" and browser.browser_type.name == "firefox":
            # Firefox stops in front of a date field; the next Tab enters it.
            expect(control).to_be_in_viewport(ratio=1)
            page.keyboard.press("Tab")
        expect(control).to_be_focused()

    try:
        goto_settled(page, renewal_base_url + PATH)
        for code in ("clinica-errada", "outra-errada"):
            page.locator("#clinic-code").fill(code)
            click_to_navigate(page.get_by_role("button", name="Ver página da clínica"))
            refused("#clinic-code", code)
            if scripted:
                assert_reflows(page)
        _capture(page, renewal_artifact_root, f"refused-code-{scripted}")

        _verified(page, renewal_base_url, data)
        for _ in range(2):
            # What another person or an old page can cause: a time that is gone.
            page.locator("[data-slot] [name=slot]").first.evaluate(
                "field => { field.value = 'gone'; }"
            )
            _end_pause(page)
            click_to_navigate(page.locator("[data-slot] button").first)
            refused("#booking-day", day)
            expect(page.locator("[data-slot]")).to_have_count(0)
            expect(page.get_by_text("Não há horários disponíveis")).to_have_count(0)
            click_to_navigate(
                page.get_by_role("button", name="Ver horários disponíveis")
            )
        expect(page.locator("[data-slot]")).to_have_count(8)
    finally:
        context.close()


def _double_confirm(page: Page) -> None:
    confirm = page.locator("[data-confirm]")
    confirm.scroll_into_view_if_needed()
    assert not confirm.evaluate(UNDER_A_FINGER_JS)
    _end_pause(page)
    assert confirm.evaluate(UNDER_A_FINGER_JS)
    with expect_document(page):
        confirm.dblclick()
    expect(confirm).to_have_count(0)


@pytest.mark.parametrize("font", ["standard", "fallback"])
def test_the_first_field_is_in_reach_and_a_second_tap_books_nothing(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    booking_profile: dict[str, str],
    font: str,
) -> None:
    day = "2031-08-15" if font == "standard" else "2031-08-18"
    data = _seed(booking_profile, day)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": 390, "height": 844},
        reduced_motion="reduce",
        service_workers="block",
    )
    page = context.new_page()

    def in_reach(field: str) -> None:
        for width, height in ((390, 844), (375, 812)):
            page.set_viewport_size({"width": width, "height": height})
            box = page.locator(field).bounding_box()
            assert box is not None
            assert box["y"] <= 316, (field, width, font, box)
        assert_work_starts(page, budget=316)
        assert_reflows(page)

    try:
        if font == "fallback":
            page.route("**/*.woff2", lambda route: route.abort())
        goto_settled(page, renewal_base_url + PATH)
        in_reach("#clinic-code")
        _select(page, renewal_base_url)
        assert_work_starts(page)
        click_to_navigate(page.get_by_role("link", name="Verificar acesso do paciente"))
        in_reach("[name=code]")
        page.locator("[name=code]").fill(data["code"])
        click_to_navigate(
            page.get_by_role("button", name="Verificar acesso do paciente")
        )
        in_reach("#booking-day")
        page.add_init_script(HOLD_ANIMATIONS_JS)
        page.locator("#booking-day").fill(day)
        click_to_navigate(page.get_by_role("button", name="Ver horários disponíveis"))
        time = page.get_by_role("button", name=FIRST_TIME)
        # Choosing a time is immediate. Only confirmation can book it.
        time.scroll_into_view_if_needed()
        assert time.evaluate(UNDER_A_FINGER_JS)
        with expect_document(page):
            time.dblclick()
        _double_confirm(page)
        answer = page.locator("[data-booking-result]")
        expect(answer).to_contain_text("Consulta marcada")
        expect(answer).to_be_focused()
        in_reach("#booking-day")
        _capture(page, renewal_artifact_root, f"booked-phone-{font}")
        click_to_navigate(answer.get_by_role("link"))
        assert page.url == renewal_base_url + "/patient/"
        with psycopg.connect(booking_profile["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant',%s,true)",
                [booking_profile["organization"]],
            )
            assert conn.execute(
                "SELECT count(*) FROM clinic_app.scheduling_appointment "
                "WHERE patient_id=%s",
                [data["patient"]],
            ).fetchone() == (1,)
    finally:
        context.close()


def test_the_accessibility_link_is_in_the_bar_and_leads_to_its_block(
    renewal_page: Page, renewal_base_url: str
) -> None:
    for width in (320, 390, 1280):
        renewal_page.set_viewport_size({"width": width, "height": 800})
        goto_settled(renewal_page, renewal_base_url + PATH)
        link = renewal_page.get_by_role("link", name="Acessibilidade")
        assert_seen(link)
        box, bar = link.bounding_box(), renewal_page.locator("header").bounding_box()
        assert box is not None
        assert bar is not None
        assert box["y"] >= 0
        assert box["y"] + box["height"] <= bar["y"] + bar["height"]
    click_to_navigate(link)
    assert renewal_page.url == renewal_base_url + "/contact/#accessibility"
    expect(renewal_page.locator("#accessibility")).to_be_in_viewport()


def test_unknown_clinic_and_get_selectors_do_not_resolve(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    """Forged selection and GET selectors never disclose a patient or a clinic."""
    goto_settled(renewal_page, renewal_base_url + PATH)
    renewal_page.locator("#clinic-code").fill("unknown-clinic")
    with expect_document(renewal_page) as navigation:
        renewal_page.get_by_role("button", name="Ver página da clínica").click()
    assert navigation.value is not None
    assert navigation.value.status == 404
    expect(renewal_page.get_by_role("alert")).to_contain_text("Clínica indisponível")
    a11y_support.check_page(
        renewal_page, renewal_base_url, renewal_artifact_root, "public-booking-unknown"
    )
    response = goto_settled(
        renewal_page, renewal_base_url + PATH + "?enrollment=synthetic-sentinel"
    )
    assert response is not None
    assert response.status == 400
    assert "synthetic-sentinel" not in renewal_page.locator("body").inner_text()
    a11y_support.check_page(
        renewal_page,
        renewal_base_url,
        renewal_artifact_root,
        "public-booking-get-denied",
    )


def test_private_invitation_form_has_no_url_selector(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    """Review access form semantics without displaying or storing a private code."""
    _select(renewal_page, renewal_base_url)
    click_to_navigate(
        renewal_page.get_by_role("link", name="Verificar acesso do paciente")
    )
    assert renewal_page.url == renewal_base_url + "/book/access/"
    code = renewal_page.locator("[name=code]")
    expect(code).to_have_attribute("type", "text")
    expect(code).to_have_attribute("autocapitalize", "none")
    expect(code).to_have_attribute("autocorrect", "off")
    assert renewal_page.locator("input[name=clinic_id]").count() == 0
    a11y_support.check_page(
        renewal_page, renewal_base_url, renewal_artifact_root, "public-booking-access"
    )
    _capture(renewal_page, renewal_artifact_root, "private-access-empty")
