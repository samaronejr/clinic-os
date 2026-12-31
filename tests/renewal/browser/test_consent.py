"""Real patient and staff consent surfaces, clinic_app serving and native forms."""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from django.utils.translation import gettext
from playwright.sync_api import expect

from renewal.browser._fixture_secrets import new_access_code
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
    reload_settled,
)
from renewal.browser._page_wait import evaluate_js
from renewal.browser._protected import decrypt, encrypt
from renewal.browser.engines import full_page_screenshot, zoom_200
from renewal.browser.test_availability import _sign_in_physician, availability_staff
from renewal.browser.test_encounter import (
    FIELDS,
    press,
    press_in_view,
    registered_physician,
    seed,
)
from renewal.browser.test_patient_access import _redeem, _watch_errors
from renewal.browser.test_retention import (
    csrf,
    post_action,
    seed_manager,
    sign_in_manager,
)

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Page, ViewportSize

__all__ = ("availability_staff",)
TEXT = (
    "Consentimento sintético para teleconsulta.\n\n"
    "A consulta será realizada por vídeo, sem gravação ou transcrição. "
    "Se houver dificuldade técnica, entre em contato com a clínica. "
    "Você pode revogar esta autorização para impedir novos usos. "
    "Os registros clínicos anteriores serão preservados. "
    "Este texto não autoriza marketing ou mensagens.\n\n"
    + "Informação complementar sintética para leitura: "
    * 12
)


def seed_patient(staff: dict[str, str]) -> dict[str, str]:
    """Create only synthetic invitation fixtures; redemption uses the real portal."""
    data = {key: str(uuid4()) for key in ("patient", "enrollment", "grant")}
    data["code"] = new_access_code()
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
                    "Paciente Sintético Consentimento".encode(),
                ),
                encrypt(conn, "intake.patient.birth_date", b"1990-01-01"),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientclinicenrollment "
            "(id,organization_id,clinic_id,patient_id,idempotency_key,"
            "create_fingerprint,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,now())",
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
            "ARRAY['enrollment_view','consent'],now()+interval '24 hours',now())",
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
    return data


def capture(page: Page, root: Path, state: str, width: int) -> None:
    folder = root / "consent"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}-{width}.png")
    assert evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth")


def publish(
    page: Page, url: str, text: str, *, purpose: str = "teleconsultation"
) -> None:
    goto_settled(page, url)
    page.locator(".consent-publish select[name=purpose]").select_option(purpose)
    page.locator("#id_text").fill(text)
    press(page, "publish")
    expect(page.locator('[role="status"]')).to_be_visible()


def accept_revoke(patient: Page, root: Path, width: int) -> str:
    with patient.expect_response(lambda r: r.request.method == "POST") as missing:
        press(patient, "accept")
    assert missing.value.status == 400
    capture(patient, root, "explicit-choice-required", width)
    open_purpose_text(patient, gettext("Teleconsultation"))
    patient.locator("#id_accepted").focus()
    patient.keyboard.press("Space")
    expect(patient.locator("#id_accepted")).to_be_checked()
    patient.keyboard.press("Tab")
    button = patient.locator('button[value="accept"]')
    expect(button).to_be_focused()
    assert button.evaluate("e => e.getBoundingClientRect().height >= 44")
    assert button.evaluate("e => getComputedStyle(e).outlineStyle !== 'none'")
    capture(patient, root, "keyboard-focus", width)
    with expect_document(patient):
        patient.keyboard.press("Enter")
    receipt = patient.locator("[data-receipt]")
    expect(receipt).to_have_attribute("data-state", "accepted")
    receipt.locator("summary").click()
    assert (
        receipt.locator(".accepted-text").text_content()
        == TEXT + "\nNova versão sintética."
    )
    capture(patient, root, "accepted-exact-receipt", width)
    receipt_id = receipt.get_attribute("data-receipt")
    assert receipt_id is not None
    assert (
        post_action(
            patient, patient.url, {"action": "delete", "acceptance_id": receipt_id}
        )
        == 403
    )
    press_in_view(patient, "revoke")
    expect(patient.locator("[data-receipt]")).to_have_attribute("data-state", "revoked")
    patient.locator("summary").click()
    capture(patient, root, "revoked-retained-receipt", width)
    reload_settled(patient)
    expect(patient.locator("[data-receipt]")).to_have_attribute("data-state", "revoked")
    return receipt_id


def verify_stored(staff: dict[str, str], receipt_id: str) -> None:
    # Native HTML form submission encodes newlines as CRLF. Preserve and
    # verify those exact received UTF-8 bytes, not DOM-normalized LF text.
    expected_text = (TEXT + "\nNova versão sintética.").replace("\n", "\r\n")
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        rows = conn.execute(
            "SELECT t.text,t.digest,a.authority,r.id IS NOT NULL "
            "FROM clinic_app.consent_consentacceptance a "
            "JOIN clinic_app.consent_consenttext t ON t.id=a.text_id "
            "LEFT JOIN clinic_app.consent_consentrevocation r ON r.acceptance_id=a.id "
            "WHERE a.id=%s",
            [receipt_id],
        ).fetchall()
        assert len(rows) == 1
        text, digest, authority, revoked = rows[0]
        plaintext = decrypt(conn, "consent.consenttext.text", bytes(text))
        assert (
            plaintext.decode("utf-8") if plaintext is not None else None,
            digest,
            authority,
            revoked,
        ) == (
            expected_text,
            hashlib.sha256(expected_text.encode()).hexdigest(),
            "patient_explicit_action",
            True,
        )


def accessibility_scenes(patient: Page, root: Path) -> None:
    patient.set_viewport_size({"width": 320, "height": 900})
    patient.locator("summary").click()
    capture(patient, root, "reflow", 320)
    patient.emulate_media(forced_colors="active", reduced_motion="reduce")
    capture(patient, root, "forced-colors-reduced-motion", 320)
    patient.emulate_media(forced_colors="none")
    zoom_context, zoomed = zoom_200(patient, java_script_enabled=False)
    goto_settled(zoomed, patient.url)
    zoomed.locator("summary").click()
    assert zoomed.evaluate("[devicePixelRatio, innerWidth]") == [2, 640]
    capture(zoomed, root, "zoom-200-layout", 640)
    zoom_context.close()


def console_report(
    root: Path, width: int, errors: list[str], patient_errors: list[str]
) -> None:
    expected_messages = {
        "Failed to load resource: the server responded with a status of 409 (Conflict)",
        "Failed to load resource: the server responded with a status "
        "of 400 (Bad Request)",
    }
    expected_conflicts = [
        error for error in patient_errors if error in expected_messages
    ]
    unexpected = errors + [
        error for error in patient_errors if error not in expected_messages
    ]
    assert not unexpected
    (root / "consent" / f"accessibility-console-{width}.json").write_text(
        json.dumps(
            {
                "console_errors": unexpected,
                "expected_http_conflicts": expected_conflicts,
                "native_no_javascript": True,
                "keyboard_acceptance": True,
                "reflow": True,
                "receipt_digest_verified": True,
                "stale_text_status": 409,
                "cross_patient_status": 403,
                "delete_status": 403,
            },
            indent=2,
        )
        + "\n"
    )


def replay_denied(page: Page, token: str, root: Path, width: int) -> None:
    open_purpose_text(page, gettext("Teleconsultation"))
    page.locator("#id_offer").evaluate("(e, token) => { e.value = token; }", token)
    page.locator("#id_accepted").check()
    with page.expect_response(lambda r: r.request.method == "POST") as response:
        press(page, "accept")
    assert response.value.status == 403
    capture(page, root, "cross-patient-denied", width)


def assert_purpose_refusals(patient: Page, token: str) -> None:
    """Distinguish an application-bound offer from invalid form taxonomy."""
    mismatched = patient.request.post(
        patient.url,
        form={
            "csrfmiddlewaretoken": csrf(patient),
            "form_owner": patient.locator('[name="form_owner"]').first.input_value(),
            "action": "accept",
            "offer": token,
            "purpose": "marketing",
            "accepted": "on",
        },
        max_redirects=0,
    )
    assert mismatched.status == 403
    assert 'id="consent-denied-title"' in mismatched.text()
    assert (
        post_action(
            patient,
            patient.url,
            {
                "action": "accept",
                "offer": token,
                "purpose": "blanket_care",
                "accepted": "on",
            },
        )
        == 400
    )


def open_purpose_text(page: Page, label: str) -> None:
    choice = page.locator(".consent-text-option").filter(
        has=page.locator("p").filter(has_text=label)
    )
    button = choice.get_by_role("button", name=gettext("Read the current text"))
    click_to_navigate(button)


def recording_choice(page: Page, text: str) -> None:
    label = gettext("Consultation recording")
    open_purpose_text(page, label)
    expect(page.locator("#id_purpose")).to_have_value("consultation_recording")
    expect(page.locator("#consent-text")).to_have_text(text)
    page.locator("#id_accepted").check()
    press(page, "accept")
    expect(page.get_by_role("main").get_by_role("status")).to_have_text(
        gettext("Consent recorded. Your receipt remains available below.")
    )
    receipt = page.locator('[data-receipt][data-state="accepted"]')
    expect(receipt).to_have_count(1)
    expect(receipt.get_by_role("heading")).to_contain_text(label)
    receipt.scroll_into_view_if_needed()


def ai_refusal(page: Page, text: str) -> None:
    label = gettext("AI assistance")
    open_purpose_text(page, label)
    expect(page.locator("#id_purpose")).to_have_value("ai_assistance")
    expect(page.locator("#consent-text")).to_have_text(text)
    expect(page.locator("#id_accepted")).not_to_be_checked()
    press(page, "refuse")
    expect(page.get_by_role("main").get_by_role("status")).to_have_text(
        gettext("Refusal recorded. Your care remains available.")
    )
    refusals = page.get_by_role("region", name=gettext("Refusals"))
    expect(refusals.get_by_role("heading", level=3)).to_contain_text(label)
    expect(refusals.locator("article p")).to_contain_text(gettext("Refused"))
    expect(page.locator("[data-receipt]")).to_have_count(1)
    expect(page.locator('[data-receipt][data-state="accepted"]')).to_contain_text(
        gettext("Consultation recording")
    )
    refusals.scroll_into_view_if_needed()


def record_encounter_refusal(page: Page, staff_url: str, encounter_url: str) -> None:
    encounter = page.locator('[data-encounter-state="open"]')
    expect(encounter).to_be_visible()
    encounter_id = encounter.get_attribute("data-encounter")
    assert encounter_id is not None
    goto_settled(page, staff_url)
    disclosure = page.get_by_role("region", name=gettext("Record an AI-use disclosure"))
    disclosure.locator("#id_disclosure-encounter_id").fill(encounter_id)
    disclosure.get_by_label(
        gettext("I informed the patient about AI assistance.")
    ).check()
    disclosure.get_by_label(gettext("The patient refused AI assistance.")).check()
    response = click_to_navigate(
        disclosure.get_by_role("button", name=gettext("Record disclosure"))
    )
    assert response is not None
    assert response.ok, response.status
    expect(page.get_by_role("main").get_by_role("status")).to_have_text(
        gettext("AI-use disclosure recorded.")
    )
    goto_settled(page, encounter_url)
    expect(page.locator("[data-encounter]")).to_have_attribute(
        "data-encounter", encounter_id
    )


def save_manual_soap(page: Page) -> None:
    note = (
        "Relato sintético registrado manualmente",
        "Observação sintética",
        "Avaliação sintética",
        "Plano sintético sem assistência de IA",
    )
    form = page.locator("#soap-form")
    for field, text in zip(FIELDS, note, strict=True):
        form.locator(f"#id_{field}").fill(text)
    press(page, "save")
    expect(page.locator("#save-state")).to_have_attribute("data-state", "saved")
    revision = page.locator("[data-saved-revision]")
    expect(revision).to_have_text("2")
    response = reload_settled(page)
    assert response is not None
    assert response.ok, response.status
    expect(revision).to_have_text("2")
    for field, text in zip(FIELDS, note, strict=True):
        textarea = form.locator(f"#id_{field}")
        # Verify the new document contains the value, not just form restoration.
        expect(textarea).to_have_text(text)
        expect(textarea).to_have_value(text)
    page.locator("#save-state").scroll_into_view_if_needed()


def test_recording_accepted_ai_refused_manual_soap_saved(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    """Record distinct patient choices and continue the encounter without AI."""
    browser = renewal_page.context.browser
    assert browser is not None
    staff = registered_physician(availability_staff)
    base = renewal_base_url
    clinic = staff["clinic_a"]
    staff_url = f"{base}/clinics/{clinic}/consent/"
    encounter_url = f"{base}/ehr/clinics/{clinic}/encounter/"
    day = "2035-06-08"
    data = seed(staff, day, patient=seed_patient(staff))
    recording_text = "Aviso sintético: autorização para gravar o áudio da consulta."
    ai_text = "Aviso sintético: o uso de IA para auxiliar no atendimento é opcional."
    viewport: ViewportSize = {"width": 1280, "height": 900}
    with browser.new_context(locale="pt-BR", java_script_enabled=False) as setup:
        admin = setup.new_page()
        sign_in_manager(admin, base, staff, seed_manager(staff))
        publish(admin, staff_url, recording_text, purpose="consultation_recording")
        publish(admin, staff_url, ai_text, purpose="ai_assistance")

    # Keep both roles in one video, but end the patient session before staff login.
    with browser.new_context(
        locale="pt-BR", viewport=viewport, java_script_enabled=False
    ) as context:
        page = context.new_page()
        _redeem(page, base, clinic, data["code"])
        goto_settled(page, f"{base}/patient/consent/")
        expect(page.locator("#consent-title")).to_have_text(
            gettext("Your consent choices")
        )
        recording_choice(page, recording_text)
        capture(page, renewal_artifact_root, "recording-accepted", viewport["width"])
        ai_refusal(page, ai_text)
        capture(page, renewal_artifact_root, "ai-refused", viewport["width"])
        goto_settled(page, f"{base}/patient/")
        click_to_navigate(page.get_by_role("button", name=gettext("Sign out")))
        expect(page.get_by_role("heading", level=1)).to_have_text(
            gettext("You are signed out")
        )

        _sign_in_physician(page, base, staff)
        goto_settled(page, f"{base}/scheduling/clinics/{clinic}/agenda/day/{day}/1/")
        press(page, "open")
        record_encounter_refusal(page, staff_url, encounter_url)
        expect(page.locator('[data-capture-action="start"]')).to_have_count(0)
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        click_to_navigate(
            page.get_by_role(
                "button", name=gettext("Review source-linked AI suggestions")
            )
        )
        unavailable = page.locator("[data-review-unavailable]")
        expect(unavailable).to_be_visible()
        expect(unavailable).to_have_text(
            gettext(
                "AI drafting is unavailable. It requires a final transcript, "
                "separate current AI consent, informed disclosure and an enabled "
                "organization policy. Manual notes remain available."
            )
        )
        expect(page.locator('button[value="generate"]:enabled')).to_have_count(0)
        capture(page, renewal_artifact_root, "scribe-unavailable", viewport["width"])
        click_to_navigate(
            page.get_by_role("link", name=gettext("Continue the note manually"))
        )

        save_manual_soap(page)
        capture(page, renewal_artifact_root, "manual-note-saved", viewport["width"])


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_accept_revoke_receipt_and_replay_denials(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff = availability_staff
    base = renewal_base_url
    root = renewal_artifact_root
    data = seed_patient(staff)
    other = seed_patient(staff)
    with (
        browser.new_context(
            viewport={"width": width, "height": 900},
            locale="pt-BR",
            java_script_enabled=False,
        ) as staff_context,
        browser.new_context(
            viewport={"width": width, "height": 900},
            locale="pt-BR",
            java_script_enabled=False,
        ) as patient_context,
    ):
        admin = staff_context.new_page()
        patient = patient_context.new_page()
        errors = _watch_errors(admin)
        patient_errors = _watch_errors(patient)
        sign_in_manager(admin, base, staff, seed_manager(staff))
        staff_url = f"{base}/clinics/{staff['clinic_a']}/consent/"
        publish(admin, staff_url, TEXT)
        _redeem(patient, base, staff["clinic_a"], data["code"])
        patient.get_by_role("link", name="Seus consentimentos").click()
        capture(patient, root, "default-empty-receipts", width)
        open_purpose_text(patient, gettext("Teleconsultation"))
        expect(patient.locator("#id_accepted")).not_to_be_checked()
        assert patient.locator("#consent-text").text_content() == TEXT
        capture(patient, root, "read-unchecked", width)
        token = patient.locator("#id_offer").input_value()
        # Exact stale editor: publication happens after this patient read.
        publish(admin, staff_url, TEXT + "\nNova versão sintética.")
        patient.locator("#id_accepted").check()
        with patient.expect_response(lambda r: r.request.method == "POST") as response:
            press(patient, "accept")
        assert response.value.status == 409
        capture(patient, root, "stale-text-conflict", width)
        assert (
            post_action(admin, staff_url, {"action": "accept", "offer": token}) == 403
        )
        # A token cannot be used for a different purpose.
        assert_purpose_refusals(patient, token)
        open_purpose_text(patient, gettext("Teleconsultation"))
        token = patient.locator("#id_offer").input_value()
        with browser.new_context(
            java_script_enabled=False, viewport={"width": width, "height": 900}
        ) as other_context:
            other_page = other_context.new_page()
            _redeem(other_page, base, staff["clinic_a"], other["code"])
            goto_settled(other_page, f"{base}/patient/consent/")
            replay_denied(other_page, token, root, width)
        receipt_id = accept_revoke(patient, root, width)
        goto_settled(admin, staff_url)
        admin.locator("#enrollment-id").fill(data["enrollment"])
        press(admin, "receipts")
        expect(admin.locator("[data-receipt]")).to_have_attribute(
            "data-state", "revoked"
        )
        admin.locator("summary").last.click()
        assert (
            admin.locator(".accepted-text").text_content()
            == TEXT + "\nNova versão sintética."
        )
        capture(admin, root, "staff-receipt", width)
        # Additional reflow/accessibility scenes share the exact same receipt.
        if width == 375:
            accessibility_scenes(patient, root)
        verify_stored(staff, receipt_id)
        console_report(root, width, errors, patient_errors)
