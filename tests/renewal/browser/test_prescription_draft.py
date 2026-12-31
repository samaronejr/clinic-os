"""Real clinic_app author/resume/conflict/deny journeys, with native form fallback."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import psycopg
import pytest
from playwright.sync_api import expect

from renewal.browser._navigation import (
    click_to_navigate,
    go_back_settled,
    goto_settled,
    reload_settled,
)
from renewal.browser._page_wait import evaluate_js
from renewal.browser._protected import decrypt
from renewal.browser.engines import full_page_screenshot
from renewal.browser.test_attachments import cookie_csrf, csrf
from renewal.browser.test_availability import (
    _sign_in_physician,
    _sign_in_receptionist,
    availability_staff,
)
from renewal.browser.test_encounter import (
    DAYS,
    press,
    press_in_view,
    registered_physician,
    seed,
)
from renewal.browser.test_patient_workspace import _patient
from renewal.browser.test_retention import post_action

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Page

__all__ = ("availability_staff",)
ITEM = {
    "medication_description": " Medicamento fictício — não utilizar ",
    "strength_form": "Concentração e forma sintéticas",
    "dose": " Dose sintética digitada  ",
    "route": "Via sintética",
    "frequency": "Frequência sintética",
    "duration": "Duração sintética",
    "quantity": "Quantidade sintética",
    "instructions": "Orientações explícitas do médico. Sem sugestões automáticas.",
}


def capture(page: Page, root: Path, state: str, width: int) -> None:
    folder = root / "prescription-draft"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}-{width}.png")
    assert evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth")


def form_data(page: Page) -> dict[str, str]:
    return cast(
        "dict[str, str]",
        page.locator("#prescription-form").evaluate(
            "form => Object.fromEntries(new FormData(form))"
        ),
    )


def failures(page: Page, root: Path, width: int) -> None:
    data = form_data(page)
    data["action"] = "save"
    for category in ("controlled", "notification", "non_controlled", "unknown"):
        response = page.request.post(page.url, form={**data, "category": category})
        assert response.status == 400
        assert "no-store" in response.headers["cache-control"]
    for field in ("patient_id", "issuer_id", "encounter_id", "draft_id"):
        response = page.request.post(page.url, form={**data, field: str(uuid4())})
        assert response.status == 403
    # Render the category error through the native surface, not a mocked response.
    page.locator("#id_category").evaluate(
        "node => node.add(new Option('Unsupported', 'controlled'))"
    )
    page.locator("#id_category").select_option("controlled")
    with page.expect_response(
        lambda response: response.request.method == "POST"
    ) as rejected:
        press(page, "save")
    assert rejected.value.status == 400
    expect(page.locator("#save-state")).to_have_attribute("data-state", "unsaved")
    expect(page.locator("#id_items-0-dose")).to_have_value(ITEM["dose"])
    capture(page, root, "category-denied", width)
    goto_settled(page, page.url)
    for field, value in ITEM.items():
        expect(page.locator(f"#id_items-0-{field}")).to_have_value(value)
    expect(page.locator("[data-draft]")).to_have_attribute("data-version", "2")


def role_denial(page: Page, staff: dict[str, str], root: Path, width: int) -> None:
    browser = page.context.browser
    assert browser is not None
    other_context = browser.new_context(viewport={"width": width, "height": 900})
    try:
        other = other_context.new_page()
        base = page.url.split("/prescription/", 1)[0]
        _sign_in_receptionist(other, base, staff)
        response = goto_settled(other, page.url)
        assert response is not None
        assert response.status == 403
        response_post = other.request.post(
            page.url,
            form={
                **form_data(page),
                "csrfmiddlewaretoken": cookie_csrf(other),
                "action": "save",
            },
        )
        assert response_post.status == 403
        capture(other, root, "reception-denied", width)
    finally:
        other_context.close()


def native_reflow(page: Page, root: Path) -> None:
    browser = page.context.browser
    assert browser is not None
    page.set_viewport_size({"width": 320, "height": 900})
    page.emulate_media(forced_colors="active", reduced_motion="reduce")
    page.locator("#id_items-0-dose").focus()
    page.keyboard.press("Tab")
    expect(page.locator("#id_items-0-route")).to_be_focused()
    capture(page, root, "keyboard-forced-colors", 320)
    native = browser.new_context(
        java_script_enabled=False,
        storage_state=page.context.storage_state(),
        viewport={"width": 640, "height": 450},
        device_scale_factor=2,
    )
    try:
        fallback = native.new_page()
        goto_settled(fallback, page.url)
        press_in_view(fallback, "save")
        expect(fallback.locator("[data-draft]")).to_have_attribute("data-version", "3")
        capture(fallback, root, "native-200-percent", 640)
    finally:
        native.close()


def long_content_and_targets(page: Page, root: Path, width: int) -> None:
    page.locator("#id_items-0-instructions").fill("Registro sintético longo. " * 70)
    assert page.locator(
        '#prescription-form input:not([type="hidden"]), '
        "#prescription-form select, #prescription-form button"
    ).evaluate_all(
        "nodes => nodes.every(node => node.getBoundingClientRect().height >= 44)"
    )
    capture(page, root, "long-content", width)
    page.locator("#id_items-0-instructions").fill(ITEM["instructions"])


def create_initial(page: Page, encounter: str, patient: str, issuer: str) -> str:
    denied = page.request.post(
        page.url,
        form={
            "csrfmiddlewaretoken": csrf(page),
            "action": "create",
            "encounter_id": encounter,
            "patient_id": patient,
            "issuer_id": issuer,
            "category": "controlled",
        },
    )
    assert denied.status == 400
    press(page, "create")
    expect(page.locator("[data-draft]")).to_have_attribute("data-version", "1")
    draft = page.locator("[data-draft]").get_attribute("data-draft")
    assert draft
    assert page.locator('input[name="patient_id"]').input_value() == patient
    assert page.locator('input[name="issuer_id"]').input_value() == issuer
    return draft


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_prescription_draft_journey(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    data = seed(staff, DAYS[width])
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR", viewport={"width": width, "height": 900}
    )
    page = context.new_page()
    errors: list[str] = []
    console_types: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: console_types.append(message.type))
    try:
        _sign_in_physician(page, base, staff)
        goto_settled(
            page,
            f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{DAYS[width]}/1/",
        )
        press(page, "open")
        encounter = page.locator("[data-encounter]").get_attribute("data-encounter")
        assert encounter
        click_to_navigate(page.get_by_role("button", name="Prescrever"))
        capture(page, root, "empty", width)
        draft = create_initial(
            page, encounter, data["patient"], staff["physician_a_id"]
        )
        second = context.new_page()
        goto_settled(second, page.url)
        for field, value in ITEM.items():
            page.locator(f"#id_items-0-{field}").fill(value)
            second.locator(f"#id_items-0-{field}").fill(value)
        press(page, "save")
        expect(page.locator("[data-draft]")).to_have_attribute("data-version", "2")
        capture(page, root, "saved", width)
        reload_settled(page)
        for field, value in ITEM.items():
            expect(page.locator(f"#id_items-0-{field}")).to_have_value(value)
        expect(page.locator("[data-draft]")).to_have_attribute("data-draft", draft)
        expect(page.locator("[data-encounter]")).to_have_attribute(
            "data-encounter", encounter
        )
        capture(page, root, "resumed", width)
        long_content_and_targets(page, root, width)
        second.locator("#id_items-0-dose").fill("Dose antiga não salva")
        with second.expect_response(
            lambda response: response.request.method == "POST"
        ) as conflict:
            press(second, "save")
        assert conflict.value.status == 409
        expect(second.locator("#id_items-0-dose")).to_have_value(
            "Dose antiga não salva"
        )
        expect(second.locator("#save-state")).to_have_attribute("data-state", "unsaved")
        capture(second, root, "stale-retained", width)
        second.close()
        failures(page, root, width)
        role_denial(page, staff, root, width)
        if width == 1280:
            native_reflow(page, root)
        assert errors == []
        (
            root / "prescription-draft" / f"accessibility-console-{width}.json"
        ).write_text(
            json.dumps(
                {
                    "width": width,
                    "page_errors": errors,
                    "console_message_types": console_types,
                    "console_note": (
                        "Expected HTTP 400/403/409 denials are exercised; "
                        "no unhandled page errors."
                    ),
                    "reflow": "passed",
                    "minimum_control_height_px": 44,
                    "native_labels": "explicit",
                    "journeys": [
                        "author",
                        "resume",
                        "category-denied",
                        "wrong-scope-denied",
                        "stale-version",
                        "role-denied",
                    ],
                },
                indent=2,
            )
            + "\n"
        )
    finally:
        context.close()


def _open_record(
    page: Page, base: str, staff: dict[str, str], day: str, kind: str
) -> str:
    """Select a different patient through the ordinary visit actions."""
    data = _patient(staff, day)
    clinic = staff["clinic_a"]
    goto_settled(page, f"{base}/scheduling/clinics/{clinic}/agenda/day/{day}/1/")
    press(page, "open")
    if kind == "vitals":
        url = f"{base}/ehr/clinics/{clinic}/patient-workspace/"
        fields = {"action": "open", "enrollment_id": data["enrollment"]}
        assert post_action(page, url, fields) == 200
        return url
    if kind == "document":
        click_to_navigate(page.locator('form[action$="/clinical-documents/"] button'))
        expect(page.locator("[data-document-kind]")).to_be_visible()
        return page.url
    click_to_navigate(page.locator('form[action$="/draft/"] button'))
    press(page, "create")
    expect(page.locator("#prescription-form")).to_be_visible()
    # The normal redirect binds the visit. The shared continuation also works.
    return f"{base}/prescription/clinics/{clinic}/draft/"


@pytest.mark.parametrize("scripts", [True, False], ids=["scripted", "native"])
@pytest.mark.parametrize("kind", ["document", "vitals", "prescription"])
def test_back_keeps_other_patients_words_out(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    kind: str,
    scripts: bool,
) -> None:
    """Back can show the last patient selected, never the previous edits."""
    base, staff = renewal_base_url, registered_physician(availability_staff)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(locale="pt-BR", java_script_enabled=scripts)
    try:
        page, other = context.new_page(), context.new_page()
        _sign_in_physician(other, base, staff)
        url = _open_record(other, base, staff, "2037-09-01", kind)
        goto_settled(page, url)
        field, marker, text = {
            "document": ("body", "draft_id", "Documento de A"),
            "vitals": ("vitals-heart_rate", "enrollment_id", "83"),
            "prescription": ("items-0-dose", "patient_id", "Dose de A"),
        }[kind]
        selector = f'input[name="{marker}"]'
        first = page.locator(selector).first.input_value()
        entry = page.locator(f'[name="{field}"]')
        entry.fill(text)
        expect(entry).to_have_value(text)
        goto_settled(page, f"{base}/workspace/")
        assert _open_record(other, base, staff, "2037-09-02", kind) == url
        goto_settled(other, url)
        second = other.locator(selector).first.input_value()
        assert first != second
        go_back_settled(page)
        expect(page.locator(selector).first).to_have_value(second)
        expect(entry).to_have_value("")
    finally:
        context.close()


def stored_duration(staff: dict[str, str], page: Page) -> str:
    """What the database has last for the first item of the draft on the page."""
    draft = page.locator("[data-draft]").get_attribute("data-draft")
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT duration FROM clinic_app.prescription_prescriptionitem "
            "WHERE draft_id=%s AND position=1 ORDER BY version DESC LIMIT 1",
            [draft],
        ).fetchone()
        assert row is not None
        text = decrypt(conn, "prescription.prescriptionitem.duration", bytes(row[0]))
    assert text is not None
    return text.decode()


def test_a_changed_prescription_is_asked_about_before_it_is_left(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    """Before a link the browser asks, before the way back the page does."""
    base, staff = renewal_base_url, registered_physician(availability_staff)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR") as context:
        page = context.new_page()
        _sign_in_physician(page, base, staff)
        _open_record(page, base, staff, "2037-09-05", "prescription")
        for field, value in ITEM.items():
            page.locator(f"#id_items-0-{field}").fill(value)
        press(page, "save")
        url, line = page.url, page.locator("#save-state")
        duration = page.locator("#id_items-0-duration")
        back = page.get_by_role("button", name="Voltar ao atendimento", exact=True)
        dialog = page.locator("#context-switch-dialog")
        # A search in the catalog changes no prescription, so nobody is asked after it.
        page.locator("#id_catalog_query").fill("Dipirona")
        expect(line).to_have_attribute("data-state", "saved")
        press(page, "catalog_search")
        expect(line).to_have_attribute("data-state", "saved")
        reopen = page.get_by_role("link", name="Reabrir versão salva", exact=True)
        click_to_navigate(reopen)
        duration.fill("5 dias")
        expect(line).to_have_text("Alterações não salvas.")
        page.once("dialog", lambda question: question.dismiss())
        with page.expect_event("dialog") as asked:
            reopen.click()
        assert asked.value.type == "beforeunload"
        # Who stays can press the page's own button again.
        render = page.locator('button[value="render_document"]')
        page.once("dialog", lambda question: question.dismiss())
        with page.expect_event("dialog"):
            render.click()
        expect(render).to_be_enabled()
        back.click()
        expect(dialog).to_be_visible()
        dialog.locator("[data-context-keep]").click()
        assert page.url == url
        expect(duration).to_have_value("5 dias")
        # Nobody is asked about saving, nor about what is saved.
        press(page, "save")
        assert stored_duration(staff, page) == "5 dias"
        click_to_navigate(back)
        click_to_navigate(page.locator('form[action$="/draft/"] button'))
        duration.fill("7 dias")
        back.click()
        click_to_navigate(dialog.locator("[data-context-discard]"))
        click_to_navigate(page.locator('form[action$="/draft/"] button'))
        expect(duration).to_have_value("5 dias")
        assert stored_duration(staff, page) == "5 dias"
