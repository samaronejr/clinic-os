"""Todo 50 patient portal v2 in a real browser, served as ``clinic_app``.

Owner access only seeds synthetic patients, invitations, an availability
window and a questionnaire draft; every patient action goes through a screen.
Every wait subscribes to a navigation, a response or a DOM state.

Evidence grid: the home runs at 1280, 768 and 375 px for a patient holding
every operation and for one holding only ``enrollment_view``; the summary test
books through the portal, receives a released synthetic charge, opens its
non-payable instructions and, once the clinic attests the synthetic
settlement, finds the rehearsal receipt (the patient's clip is recorded for
the QA artifact); the recovery test saves a questionnaire draft, loses
the session, re-enters with a new code and finds the draft; the matrix test
adds 320 px reflow, forced colors, reduced motion, 200% zoom, the keyboard
path and the JavaScript-off baseline; the destination test opens every
destination (and the waitlist offers page) at 1280, 375 and 320 px and finds
exactly one way back and one link to the visible non-AI support panel first;
the access gate shows the same panel; the data-rights test files a correction and an
access request and downloads the verifiable copy on an emulated phone; the
staff-queue test has management start and answer a filed correction, which the
patient then sees answered; the preferences test keeps display choices
server-side; the access-log test seeds a guardian grant through its real
guards and two delegate reads, and the represented patient's own access log at
1280 and 375 px lists both, translated, with no emergency review status. No page
registers a service worker, asks for notification permission or writes browser
storage. Axe must report zero violations of any impact on every portal state
captured here.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import TYPE_CHECKING, Final, Literal
from uuid import uuid4

import psycopg
import pytest
from django.utils.translation import gettext
from playwright.sync_api import expect
from psycopg.types.json import Jsonb

from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import new_access_code
from renewal.browser._navigation import click_to_navigate, expect_document, goto_settled
from renewal.browser._page_wait import evaluate_js
from renewal.browser._protected import encrypt
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import (
    full_page_screenshot,
    mobile_context,
    new_context,
    zoom_200,
)
from renewal.browser.test_availability import availability_staff
from renewal.browser.test_billing import (
    AMOUNT,
    CODE_PREFIX,
    confirm_settlement,
    create_charge,
    expect_state,
    issue_and_code,
    ledger_url,
)
from renewal.browser.test_encounter import press
from renewal.browser.test_patient_access import (
    MIN_TARGET_PX,
    _no_overflow,
    _overflowing,
    _redeem,
    _tab_until,
    _watch_errors,
)
from renewal.browser.test_questionnaires import QUESTIONS
from renewal.browser.test_retention import seed_manager, sign_in_manager
from renewal.browser.test_self_booking import _choose_day, _confirm

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Browser, BrowserContext, Page, Route
    from psycopg.rows import TupleRow

__all__ = ("availability_staff",)

ALL_OPERATIONS: Final = (
    "enrollment_view",
    "questionnaires",
    "booking",
    "records",
    "consent",
    "teleconsult",
    "billing",
    "messages",
)
DESTINATION_ORDER: Final = (
    "appointments",
    "messages",
    "questionnaires",
    "teleconsult",
    "results",
    "documents",
    "records",
    "charges",
    "consent",
    "preferences",
    "data-requests",
)
# Destinations keyed to ``enrollment_view`` stay open for a summary-only session.
LIMITED_ORDER: Final = ("preferences", "data-requests")
CORRECTION: Final = "Sintético: o telefone do cadastro mudou."
MATRIX_WIDTHS: Final = (1280, 768, 375)
DESTINATION_WIDTHS: Final = (1280, 375, 320)
HOME_PATH: Final = "/patient/"
DRAFT: Final = "Rascunho sintético preservado"
FORBIDDEN: Final = 403
TARGETS_JS: Final = (
    "Array.from(document.querySelectorAll("
    "'main a[href], main button, main input:not([type=hidden]), main select,"
    " main summary'))"
    ".filter((element) => element.getClientRects().length > 0)"
    ".map((element) => { const box = element.getBoundingClientRect();"
    " return [element.id || element.textContent.trim().slice(0, 40),"
    " Math.round(box.width), Math.round(box.height)]; })"
)
STORAGE_JS: Final = """async () => ({
  local: window.localStorage.length,
  session: Object.entries(window.sessionStorage),
  caches: 'caches' in window ? (await caches.keys()).length : 0,
  databases: indexedDB.databases ? (await indexedDB.databases()).length : 0,
  workers: navigator.serviceWorker
    ? (await navigator.serviceWorker.getRegistrations()).length : 0,
  notifications: 'Notification' in window ? Notification.permission : 'default',
})"""
FONT_SIZE_JS: Final = "getComputedStyle(document.documentElement).fontSize"


def _seed(
    staff: dict[str, str],
    *,
    name: str,
    operations: tuple[str, ...],
    day: str | None = None,
    questionnaire: bool = False,
) -> dict[str, str]:
    data = {
        key: str(uuid4())
        for key in ("patient", "enrollment", "grant", "template", "response")
    }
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
                encrypt(conn, "intake.patient.full_name", name.encode()),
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
        _grant(conn, staff, data, operations, data["code"])
        if day is not None:
            conn.execute(
                "INSERT INTO clinic_app.scheduling_availabilityblock "
                "(id,organization_id,clinic_id,practitioner_id,start_at,end_at,"
                "idempotency_key,create_fingerprint,created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now())",
                [
                    str(uuid4()),
                    staff["organization"],
                    staff["clinic_a"],
                    staff["physician_a_id"],
                    day + " 11:00+00",
                    day + " 15:00+00",
                    str(uuid4()),
                    secrets.token_bytes(32),
                ],
            )
        if questionnaire:
            conn.execute(
                "INSERT INTO clinic_app.intake_questionnairetemplate "
                "(id,organization_id,clinic_id,key,version,title,questions,created_at)"
                " VALUES (%s,%s,%s,%s,1,%s,%s,now())",
                [
                    data["template"],
                    staff["organization"],
                    staff["clinic_a"],
                    data["template"],
                    "Pré-consulta sintética do portal",
                    Jsonb(QUESTIONS),
                ],
            )
            conn.execute(
                "INSERT INTO clinic_app.intake_questionnaireresponse "
                "(id,organization_id,clinic_id,patient_id,enrollment_id,template_id,"
                "state,revision,restricted_from_delegates,created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,'draft',1,true,now(),now())",
                [
                    data["response"],
                    staff["organization"],
                    staff["clinic_a"],
                    data["patient"],
                    data["enrollment"],
                    data["template"],
                ],
            )
    return data


def _grant(
    conn: psycopg.Connection[TupleRow],
    staff: dict[str, str],
    data: dict[str, str],
    operations: tuple[str, ...],
    code: str,
) -> None:
    conn.execute(
        "INSERT INTO clinic_app.intake_patientaccessgrant "
        "(id,organization_id,clinic_id,patient_id,enrollment_id,issued_by_id,"
        "issued_by_label,secret_hash,operations,expires_at,created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,'Synthetic',%s,%s::varchar(32)[],"
        "now()+interval '24 hours',now())",
        [
            str(uuid4()),
            staff["organization"],
            staff["clinic_a"],
            data["patient"],
            data["enrollment"],
            staff["receptionist_id"],
            hashlib.sha256(code.encode()).digest(),
            list(operations),
        ],
    )


def _reissue(staff: dict[str, str], data: dict[str, str]) -> str:
    code = new_access_code()
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        _grant(conn, staff, data, ("enrollment_view", "questionnaires"), code)
    return code


def _expire_sessions(staff: dict[str, str], patient_id: str) -> None:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "UPDATE clinic_app.intake_patientsession "
            "SET created_at=now()-interval '9 hours', "
            "expires_at=now()-interval '1 minute' WHERE patient_id=%s",
            [patient_id],
        )


def _context(
    browser: Browser,
    width: int,
    *,
    forced_colors: Literal["active", "none"] = "none",
    java_script_enabled: bool = True,
    video: Path | None = None,
) -> BrowserContext:
    return new_context(
        browser,
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": width, "height": 900},
        reduced_motion="reduce",
        forced_colors=forced_colors,
        java_script_enabled=java_script_enabled,
        record_video_dir=None if video is None else str(video),
        record_video_size=None if video is None else {"width": width, "height": 900},
    )


def _capture(page: Page, root: Path, state: str) -> None:
    folder = root / "portal"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}.png")
    assert _no_overflow(page), _overflowing(page)


def _small_targets(page: Page) -> list[list[object]]:
    return [
        target
        for target in evaluate_js(page, TARGETS_JS)
        if int(target[1]) < MIN_TARGET_PX or int(target[2]) < MIN_TARGET_PX
    ]


def _axe_clean(page: Page, base: str, root: Path, state: str) -> None:
    report = check_page(page, base, root, f"portal-{state}")
    assert report["violations"] == 0, report


def _destinations(page: Page) -> list[str]:
    return [
        str(key)
        for key in page.locator("[data-portal-destination]").evaluate_all(
            "(items) => items.map((item) => item.dataset.portalDestination)"
        )
    ]


def _no_browser_storage(page: Page) -> None:
    """No clinical text can persist: no storage, cache, worker or push permission.

    The shared shell's htmx keeps only the current path for its history, and a
    portal path carries no record selector (selectors travel in POST bodies).
    """
    state = page.evaluate(STORAGE_JS)
    session = state.pop("session")
    assert state == {
        "local": 0,
        "caches": 0,
        "databases": 0,
        "workers": 0,
        "notifications": "default",
    }
    assert [key for key, _value in session] in ([], ["htmx-current-path-for-history"])
    assert all(
        value.startswith("/patient/") and "?" not in value for _key, value in session
    ), session


@pytest.mark.parametrize("width", MATRIX_WIDTHS)
def test_home_lists_only_granted_destinations_and_never_placeholders(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff = availability_staff
    full = _seed(
        staff, name=f"Paciente Sintético Portal {width}", operations=ALL_OPERATIONS
    )
    limited = _seed(
        staff,
        name=f"Paciente Sintético Restrito {width}",
        operations=("enrollment_view",),
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, width) as context:
        page = context.new_page()
        errors = _watch_errors(page)
        _redeem(page, renewal_base_url, staff["clinic_a"], full["code"])
        expect(page.locator("[data-portal-home]")).to_be_visible()
        assert assert_seen(page.locator("h1")) == ["Olá, Paciente"]
        assert "Paciente Sintético" not in page.title()
        body_size = page.evaluate(
            "parseFloat(getComputedStyle(document.body).fontSize)"
        )
        assert body_size >= 17
        assert_work_starts(page)
        assert_reflows(page)
        expect(page.locator("[data-work-start] a")).to_have_text("Agendar consulta")
        expect(page.locator("#patient-name")).to_have_text(
            f"Paciente Sintético Portal {width}"
        )
        assert _destinations(page) == list(DESTINATION_ORDER)
        expect(page.locator("#messages-link")).to_have_attribute(
            "href", "/patient/messages/"
        )
        _expect_support_panel(page)
        expect(page.locator("[data-portal-delegate]")).to_have_count(0)
        assert _small_targets(page) == []
        _axe_clean(page, renewal_base_url, renewal_artifact_root, f"home-{width}")
        _capture(page, renewal_artifact_root, f"home-{width}")
        _no_browser_storage(page)
        click_to_navigate(page.locator("#teleconsult-link"))
        assert page.url.endswith("/patient/teleconsult/")
        assert errors == []
    with _context(browser, width) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, staff["clinic_a"], limited["code"])
        expect(page.locator("[data-portal-home]")).to_be_visible()
        assert _destinations(page) == list(LIMITED_ORDER)
        assert_work_starts(page)
        expect(page.locator('a[href="/patient/appointments/"]')).to_have_count(0)
        expect(page.locator("[data-portal-empty]")).to_have_count(0)
        for name in (
            "Suas consultas",
            "Suas cobranças",
            "Teleconsulta",
            "Seus registros",
        ):
            expect(page.get_by_role("link", name=name)).to_have_count(0)
        _axe_clean(page, renewal_base_url, renewal_artifact_root, f"limited-{width}")
        _capture(page, renewal_artifact_root, f"limited-{width}")


def _expect_next_visit(patient: Page, day: str, physician: str) -> None:
    next_visit = patient.locator("[data-portal-next] time")
    expect(next_visit).to_have_attribute("datetime", f"{day}T08:00")
    assert_work_starts(patient)
    assert_reflows(patient)
    assert assert_seen(next_visit) == ["08:00"]
    assert next_visit.evaluate("el => getComputedStyle(el).fontSize") == "32px"
    card = patient.locator("[data-work-start][data-portal-next]")
    expect(card).to_contain_text("Terça, 3 de julho")
    expect(card).to_contain_text("Agendada")
    expect(card).not_to_contain_text("11:00")
    expect(card).not_to_contain_text(physician)
    expect(card.get_by_role("link", name="Ver consulta")).to_have_attribute(
        "href", "/patient/appointments/"
    )
    expect(card.locator("[data-appointment-status]")).to_have_attribute(
        "data-appointment-status", "scheduled"
    )


def test_summaries_follow_booking_and_released_synthetic_charge(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    day = "2035-07-03"
    data = _seed(
        staff,
        name="Paciente Sintético Resumo",
        operations=ALL_OPERATIONS,
        day=day,
        questionnaire=True,
    )
    manager = seed_manager(staff)
    browser = renewal_page.context.browser
    assert browser is not None
    # The patient journey (book, then open the released synthetic charge) is
    # recorded for the todo 50 QA artifact; the clip holds synthetic data only.
    video = renewal_artifact_root / "portal" / "video"
    with (
        _context(browser, 375, video=video) as patient_context,
        _context(browser, 1280) as staff_context,
    ):
        patient = patient_context.new_page()
        admin = staff_context.new_page()
        errors = _watch_errors(patient)
        _redeem(patient, base, staff["clinic_a"], data["code"])
        expect(patient.locator("[data-portal-next]")).to_have_count(0)
        expect(patient.locator('[data-pending="questionnaires"] .badge')).to_have_text(
            "1"
        )
        expect(patient.locator('[data-pending="charges"]')).to_have_count(0)
        _capture(patient, renewal_artifact_root, "summary-before")

        click_to_navigate(patient.locator("#appointments-link"))
        _choose_day(patient, day)
        click_to_navigate(patient.locator("[data-slot] button").first)
        _confirm(patient)
        expect(patient.locator("[data-appointment]")).to_have_count(1)
        goto_settled(patient, f"{base}/patient/")
        _expect_next_visit(patient, day, staff["physician_a"])

        sign_in_manager(admin, base, staff, manager)
        charge_url = create_charge(
            admin, ledger_url(base, staff), data["patient"], AMOUNT
        )
        issue_and_code(admin)
        press(admin, "release")
        expect(admin.locator("[data-released]")).to_have_attribute(
            "data-released", "true"
        )

        goto_settled(patient, f"{base}/patient/")
        expect(patient.locator('[data-pending="charges"] .badge')).to_have_text("1")
        _axe_clean(patient, base, renewal_artifact_root, "summary-after")
        _capture(patient, renewal_artifact_root, "summary-after")
        click_to_navigate(patient.locator('[data-pending="charges"] a'))
        click_to_navigate(patient.locator("[data-charge] a"))
        back = patient.locator("[data-portal-back-link]")
        expect(back).to_have_attribute("href", "/patient/charges/")
        expect(back).to_have_text(gettext("Back to your charges"))
        _expect_support(patient)
        expect_state(patient, "pending")
        assert str(patient.locator("[data-code]").text_content()).startswith(
            CODE_PREFIX
        )
        _capture(patient, renewal_artifact_root, "summary-instructions")
        _attested_receipt(admin, patient, charge_url, renewal_artifact_root)
        goto_settled(patient, f"{base}/patient/")
        expect(patient.locator('[data-pending="charges"]')).to_have_count(0)
        assert errors == []


def _attested_receipt(admin: Page, patient: Page, charge_url: str, root: Path) -> None:
    """Only a stored, attested settlement turns the open charge to paid.

    The synthetic rehearsal ends with a receipt that never reads as money.
    """
    patient_charge_url = patient.url
    goto_settled(admin, charge_url)
    confirm_settlement(admin, AMOUNT)
    expect_state(admin, "paid")
    goto_settled(patient, patient_charge_url)
    expect_state(patient, "paid")
    expect(patient.locator("[data-receipt] [data-synthetic-receipt]")).to_be_visible()
    assert CODE_PREFIX not in str(patient.content())
    _capture(patient, root, "summary-receipt")


def _expect_support_panel(page: Page) -> None:
    support = page.locator("#portal-help[data-portal-help]")
    expect(support).to_have_count(1)
    expect(support).to_be_visible()
    emergency = support.locator('a[href="tel:192"]')
    expect(emergency).to_have_text(gettext("In an emergency, call 192."))
    expect(emergency).to_be_visible()
    box = emergency.bounding_box()
    assert box is not None
    assert min(box["width"], box["height"]) >= MIN_TARGET_PX


def _expect_support(page: Page) -> None:
    link = page.locator("[data-portal-back] [data-portal-help-link]")
    expect(link).to_have_count(1)
    expect(link).to_have_attribute("href", "#portal-help")
    _expect_support_panel(page)


def _expect_one_way_back(page: Page, href: str) -> None:
    back = page.locator("[data-portal-back] [data-portal-back-link]")
    expect(back).to_have_count(1)
    expect(back).to_have_attribute("href", href)
    expect(page.locator(".eyebrow")).to_have_count(0)
    _expect_support(page)


@pytest.mark.parametrize("width", DESTINATION_WIDTHS)
def test_every_destination_opens_with_one_way_back_to_the_portal(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff = availability_staff
    base = renewal_base_url
    data = _seed(
        staff, name=f"Paciente Sintético Destinos {width}", operations=ALL_OPERATIONS
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, width) as context:
        page = context.new_page()
        errors = _watch_errors(page)
        _redeem(page, base, staff["clinic_a"], data["code"])
        for key in DESTINATION_ORDER:
            click_to_navigate(page.locator(f"#{key}-link"))
            _expect_one_way_back(page, HOME_PATH)
            expect(
                page.get_by_role("link", name=gettext("Back to the portal"))
            ).to_have_count(1)
            assert _small_targets(page) == []
            _axe_clean(page, base, renewal_artifact_root, f"{key}-{width}")
            _capture(page, renewal_artifact_root, f"{key}-{width}")
            _no_browser_storage(page)
            click_to_navigate(page.locator("[data-portal-back-link]"))
            expect(page.locator("[data-portal-home]")).to_be_visible()
        click_to_navigate(page.locator("#appointments-link"))
        click_to_navigate(page.get_by_role("link", name="Suas ofertas de horário"))
        _expect_one_way_back(page, HOME_PATH)
        assert _small_targets(page) == []
        _axe_clean(page, base, renewal_artifact_root, f"offers-{width}")
        _capture(page, renewal_artifact_root, f"offers-{width}")
        assert errors == []


def test_expired_session_keeps_the_saved_draft_and_explains_reentry(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    data = _seed(
        staff,
        name="Paciente Sintético Rascunho",
        operations=("enrollment_view", "questionnaires"),
        questionnaire=True,
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375) as context:
        page = context.new_page()
        _redeem(page, base, staff["clinic_a"], data["code"])
        click_to_navigate(page.locator("#questionnaires-link"))
        press(page, "open")
        page.locator("#id_q_text").fill(DRAFT)
        press(page, "save")
        expect(page.locator("#id_q_text")).to_have_value(DRAFT)
        _expire_sessions(staff, data["patient"])
        page.locator("#id_q_text").fill(DRAFT + " não salvo")
        with expect_document(page, wait_until="boosted_post") as denied:
            page.locator('button[value="save"]').click()
        assert denied.value.status == FORBIDDEN
        expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
        expect(page.get_by_role("textbox")).to_have_value(DRAFT + " não salvo")
        _no_browser_storage(page)

        # Leave the copy open. Reopening the expired address in another tab
        # must show the access gate, never the other tab's unsaved answer.
        recovery = page
        page = context.new_page()
        goto_settled(page, recovery.url)
        expect(page.locator('[data-patient-gate="required"]')).to_be_visible()
        expect(page.locator("[data-gate-drafts]")).to_be_visible()
        _expect_support_panel(page)
        assert DRAFT not in page.content()
        _axe_clean(page, base, renewal_artifact_root, "gate-expired")
        _capture(page, renewal_artifact_root, "gate-expired")

        _redeem(page, base, staff["clinic_a"], _reissue(staff, data))
        click_to_navigate(page.locator("#questionnaires-link"))
        press(page, "open")
        expect(page.locator("#id_q_text")).to_have_value(DRAFT)
        _capture(page, renewal_artifact_root, "draft-recovered")
        _no_browser_storage(page)


def test_reflow_zoom_forced_colors_keyboard_and_native_baseline(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    browser = renewal_page.context.browser
    assert browser is not None
    data = _seed(staff, name="Paciente Sintético Matriz", operations=ALL_OPERATIONS)
    with _context(browser, 320, forced_colors="active") as context:
        page = context.new_page()
        _redeem(page, base, staff["clinic_a"], data["code"])
        _capture(page, renewal_artifact_root, "reflow-320-forced-colors")
        focused: list[str] = []
        _tab_until(page, page.get_by_role("button", name=gettext("Sign out")), focused)
        _tab_until(page, page.get_by_role("link", name="Agendar consulta"), focused)
        for key in DESTINATION_ORDER:
            _tab_until(
                page,
                page.locator(f'[data-portal-destination="{key}"] a'),
                focused,
            )
        _tab_until(page, page.locator('a[href="tel:192"]'), focused)
        page.keyboard.press("Shift+Tab")
        expect(page.locator("#data-requests-link")).to_be_focused()
        zoom_context, zoomed = zoom_200(page)
        with zoom_context:
            goto_settled(zoomed, f"{base}/patient/")
            assert _no_overflow(zoomed), _overflowing(zoomed)
            _capture(zoomed, renewal_artifact_root, "zoom-200")
    native = _seed(staff, name="Paciente Sintético Nativo", operations=ALL_OPERATIONS)
    with _context(browser, 375, java_script_enabled=False) as context:
        page = context.new_page()
        _redeem(page, base, staff["clinic_a"], native["code"])
        assert _destinations(page) == list(DESTINATION_ORDER)
        click_to_navigate(page.get_by_role("button", name=gettext("Sign out")))
        expect(page.locator('[data-patient-gate="signed_out"]')).to_be_visible()
        _expect_support_panel(page)
        _capture(page, renewal_artifact_root, "native-signed-out")


@pytest.mark.parametrize("profile", ["iphone-15", "pixel-8"])
def test_data_rights_are_filed_and_the_copy_downloads_on_a_phone(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    profile: str,
) -> None:
    staff = availability_staff
    base = renewal_base_url
    data = _seed(
        staff, name=f"Paciente Sintético Direitos {profile}", operations=ALL_OPERATIONS
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with mobile_context(browser, profile) as context:
        page = context.new_page()
        errors = _watch_errors(page)
        _redeem(page, base, staff["clinic_a"], data["code"])
        click_to_navigate(page.locator("#data-requests-link"))
        _expect_one_way_back(page, HOME_PATH)
        forms = page.locator("[data-data-request-form]")
        expect(forms).to_have_count(5)
        expect(
            page.locator("[data-data-sharing] [data-sharing-live=true]")
        ).to_have_count(0)
        _axe_clean(page, base, renewal_artifact_root, f"data-rights-{profile}")
        _capture(page, renewal_artifact_root, f"data-rights-{profile}")
        page.locator("#request-details").fill(CORRECTION)
        with expect_document(page, wait_until="boosted_post") as sent:
            page.locator(
                '[data-data-request-form="correction"] button[type=submit]'
            ).click()
        assert sent.value.status == 200
        expect(page.locator('[data-data-request-state="received"]')).to_have_count(1)
        expect(page.locator(".feedback--success")).to_be_visible()
        assert CORRECTION not in page.content()
        click_to_navigate(
            page.locator('[data-data-request-form="access"] button[type=submit]')
        )
        expect(page.locator('[data-data-request-state="received"]')).to_have_count(2)
        export = page.locator("[data-data-request-export]")
        expect(export).to_have_count(1)
        with page.expect_download() as received:
            export.click()
        assert received.value.suggested_filename.startswith("meus-dados-")
        assert received.value.failure() is None
        assert _small_targets(page) == []
        _axe_clean(page, base, renewal_artifact_root, f"data-rights-filed-{profile}")
        _capture(page, renewal_artifact_root, f"data-rights-filed-{profile}")
        _no_browser_storage(page)
        assert errors == []


def test_management_answers_a_filed_request_from_the_staff_queue(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    data = _seed(staff, name="Paciente Sintético Pedido", operations=ALL_OPERATIONS)
    # The suite shares one clinic, so this correction names its own row.
    correction = f"{CORRECTION} Pedido {uuid4().hex[:8]}"
    manager = seed_manager(staff)
    browser = renewal_page.context.browser
    assert browser is not None
    with (
        _context(browser, 375) as patient_context,
        _context(browser, 1280) as staff_context,
    ):
        patient = patient_context.new_page()
        admin = staff_context.new_page()
        errors = _watch_errors(admin)
        _redeem(patient, base, staff["clinic_a"], data["code"])
        click_to_navigate(patient.locator("#data-requests-link"))
        patient.locator("#request-details").fill(correction)
        with expect_document(patient, wait_until="boosted_post") as sent:
            patient.locator(
                '[data-data-request-form="correction"] button[type=submit]'
            ).click()
        assert sent.value.status == 200
        expect(patient.locator('[data-data-request-state="received"]')).to_have_count(1)

        sign_in_manager(admin, base, staff, manager)
        goto_settled(admin, f"{base}/intake/clinics/{staff['clinic_a']}/data-requests/")
        row = admin.locator("[data-staff-request]").filter(
            has=admin.locator("[data-staff-request-details]", has_text=correction)
        )
        expect(row).to_have_count(1)
        expect(row).to_have_attribute("data-staff-request-state", "received")
        _axe_clean(admin, base, renewal_artifact_root, "staff-queue")
        _capture(admin, renewal_artifact_root, "staff-queue")
        click_to_navigate(row.locator('button[value="start"]'))
        expect(row).to_have_attribute("data-staff-request-state", "in_progress")
        click_to_navigate(row.locator('button[value="fulfill"]'))
        expect(row).to_have_attribute("data-staff-request-state", "fulfilled")
        _axe_clean(admin, base, renewal_artifact_root, "staff-queue-answered")
        _capture(admin, renewal_artifact_root, "staff-queue-answered")

        goto_settled(patient, f"{base}/patient/data-requests/")
        answered = patient.locator('[data-data-request-state="fulfilled"]')
        expect(answered).to_have_count(1)
        assert correction not in patient.content()
        assert errors == []


def test_display_preferences_stay_server_side_and_push_stays_unavailable(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    data = _seed(staff, name="Paciente Sintético Exibição", operations=ALL_OPERATIONS)
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375) as context:
        page = context.new_page()
        errors = _watch_errors(page)
        _redeem(page, base, staff["clinic_a"], data["code"])
        standard = page.evaluate(FONT_SIZE_JS)
        click_to_navigate(page.locator("#preferences-link"))
        expect(page.locator("[data-push-unavailable]")).to_be_visible()
        _axe_clean(page, base, renewal_artifact_root, "preferences")
        _capture(page, renewal_artifact_root, "preferences")
        page.locator("#text-size-large").check()
        page.locator("#contrast-high").check()
        click_to_navigate(page.locator("[data-display-save]"))
        expect(page.locator(".feedback--success")).to_be_visible()
        assert page.evaluate(FONT_SIZE_JS) != standard
        _axe_clean(page, base, renewal_artifact_root, "preferences-large-contrast")
        _capture(page, renewal_artifact_root, "preferences-large-contrast")
        click_to_navigate(page.locator("[data-portal-back-link]"))
        expect(page.locator("[data-portal-home]")).to_be_visible()
        assert page.evaluate(FONT_SIZE_JS) != standard
        assert _small_targets(page) == []
        _axe_clean(page, base, renewal_artifact_root, "home-large-contrast")
        _capture(page, renewal_artifact_root, "home-large-contrast")
        _no_browser_storage(page)
        assert errors == []


ACCESS_LOG_PATH: Final = "/patient/security/access-log/"
ACCESS_LOG_WIDTHS: Final = (1280, 375)


def _seed_delegate_reads(
    staff: dict[str, str],
    represented: dict[str, str],
    delegate: dict[str, str],
    *,
    operations: tuple[str, ...] = ("records",),
) -> str:
    """Seed scanned evidence, a guardian grant through its guards, and two reads.

    Each step runs as the actor its guard requires: the physician owns the
    documentation encounter and its scanned evidence, a clinic admin requests,
    verifies and activates the grant. The two delegate-access rows are the ones
    the recorder writes after a released-record and a result read.
    """
    manager = seed_manager(staff)
    encounter, attachment, grant = (str(uuid4()) for _ in range(3))
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "SELECT set_config('app.current_user_id',%s,true)",
            [staff["physician_a_id"]],
        )
        conn.execute(
            "INSERT INTO clinic_app.ehr_encounter (id,state,revision,created_at,"
            "clinic_id,organization_id,patient_id,physician_id,unscheduled_reason) "
            "VALUES (%s,'open',1,now(),%s,%s,%s,%s,'documentation_only')",
            [
                encounter,
                staff["clinic_a"],
                staff["organization"],
                represented["patient"],
                staff["physician_a_id"],
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.ehr_clinicalattachment (id,storage_key,"
            "file_name,declared_type,detected_type,size_bytes,sha256,state,"
            "scan_attempts,scan_reason,created_at,clinic_id,encounter_id,"
            "organization_id,patient_id,uploader_id) VALUES (%s,%s,"
            "'autoridade-sintetica.pdf','application/pdf','application/pdf',64,%s,"
            "'quarantined',0,'',now(),%s,%s,%s,%s,%s)",
            [
                attachment,
                secrets.token_hex(32),
                secrets.token_hex(32),
                staff["clinic_a"],
                encounter,
                staff["organization"],
                represented["patient"],
                staff["physician_a_id"],
            ],
        )
        conn.execute(
            "UPDATE clinic_app.ehr_clinicalattachment SET state='available',"
            "scan_attempts=1,scanned_at=now() WHERE id=%s",
            [attachment],
        )
        conn.execute(
            "SELECT set_config('app.current_user_id',%s,true)", [manager["id"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.identity_patientdelegategrant (id,"
            "authority_kind,purposes,operations,state,revision,idempotency_key,"
            "expires_at,created_at,organization_id,clinic_id,"
            "represented_enrollment_id,delegate_enrollment_id,"
            "evidence_attachment_id,requested_by_id) VALUES (%s,'legal_guardian_minor',"
            "%s::varchar(32)[],%s::varchar(32)[],'pending_verification',1,%s,"
            "now()+interval '30 days',now(),%s,%s,%s,%s,%s,%s)",
            [
                grant,
                ["care_processing"],
                list(operations),
                str(uuid4()),
                staff["organization"],
                staff["clinic_a"],
                represented["enrollment"],
                delegate["enrollment"],
                attachment,
                manager["id"],
            ],
        )
        conn.execute(
            "UPDATE clinic_app.identity_patientdelegategrant SET state='verified',"
            "revision=2,verified_by_id=%s WHERE id=%s",
            [manager["id"], grant],
        )
        conn.execute(
            "UPDATE clinic_app.identity_patientdelegategrant SET state='active',"
            "revision=3 WHERE id=%s",
            [grant],
        )
        for record_type, minutes in (("clinical_record", 20), ("result", 5)):
            conn.execute(
                "INSERT INTO clinic_app.identity_delegateaccessevent (id,"
                "organization_id,clinic_id,grant_id,enrollment_id,record_type,"
                "accessed_at) VALUES (%s,%s,%s,%s,%s,%s,"
                "now()-make_interval(mins => %s))",
                [
                    str(uuid4()),
                    staff["organization"],
                    staff["clinic_a"],
                    grant,
                    represented["enrollment"],
                    record_type,
                    minutes,
                ],
            )
    return grant


@pytest.mark.parametrize("scripted", [False, True], ids=["native", "scripted"])
def test_switching_portals_never_greets_a_representative_as_the_patient(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    scripted: bool,
) -> None:
    staff = availability_staff
    represented = _seed(staff, name="Juliana Sintética", operations=ALL_OPERATIONS)
    delegate = _seed(staff, name="Sol", operations=ALL_OPERATIONS)
    grant = _seed_delegate_reads(
        staff, represented, delegate, operations=("records", "enrollment_view")
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375, java_script_enabled=scripted) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, staff["clinic_a"], delegate["code"])
        switch = page.locator("#portal-switch-grant")
        submit = page.locator("[data-portal-switch] button")
        assert assert_seen(page.locator("h1")) == ["Olá, Sol"]
        switch.select_option(grant)
        click_to_navigate(submit)
        # The viewport helpers settle through requestAnimationFrame.
        if scripted:
            assert_work_starts(page)
            assert_reflows(page)
        marker = page.locator("[data-work-start]")
        assert_seen(marker.locator("a").first)
        box = marker.bounding_box()
        assert box is not None
        assert box["y"] <= 320
        assert _no_overflow(page), _overflowing(page)
        assert assert_seen(page.locator("h1")) == ["Portal de Juliana"]
        assert_seen(page.locator("h1 + [data-portal-delegate]"))
        expect(page.locator("#patient-name")).to_have_text("Juliana Sintética")
        expect(page.locator("main")).not_to_contain_text("Olá,")
        expect(page.locator("#appointments-link")).to_have_count(0)
        _capture(page, renewal_artifact_root, f"represented-{scripted}")
        switch.select_option("")
        click_to_navigate(submit)
        assert assert_seen(page.locator("h1")) == ["Olá, Sol"]
        expect(page.locator("[data-portal-delegate]")).to_have_count(0)
        assert _destinations(page) == list(DESTINATION_ORDER)


def _family_forms(page: Page, base: str) -> None:
    """Replay the original tab's envelope. No action may reach dispatch."""
    fields = {
        key: page.locator(f"[data-slot] input[name={key}]").first.input_value()
        for key in ("form_owner", "csrfmiddlewaretoken")
    }
    for destination, action in (
        ("appointments", "cancel"),
        ("appointments", "reschedule"),
        ("offers", "accept"),
        ("messages", "reply"),
        ("data-requests", "submit"),
        ("questionnaires", "save"),
        ("preferences", "display"),
        ("consent", "accept"),
        ("teleconsult", "join"),
        ("outreach", "out"),
        ("feedback", "score"),
    ):
        response = page.request.post(
            f"{base}/patient/{destination}/",
            form={**fields, "action": action},
        )
        assert response.status == FORBIDDEN, destination
        assert response.headers.get("x-form-changed") == "1", destination
        assert "outra pessoa" in response.text(), destination


def _move_and_cancel(page: Page) -> None:
    for action in ("choose", "cancel"):
        click_to_navigate(page.locator(f'button[value="{action}"]'))
        if action == "choose":
            click_to_navigate(page.locator("[data-slot] button").last)
        expect(page.locator("[data-review]")).to_contain_text("Sofia Sintética")
        _confirm(page)
        expect(page.locator("[data-booking-result]")).to_contain_text("Sofia Sintética")
    expect(page.locator('[data-status="cancelled"]')).to_have_count(1)


@pytest.mark.parametrize("scripted", [False, True])
@pytest.mark.parametrize("stage", ["time", "review", "same"])
def test_family_booking_keeps_the_person_shown(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    scripted: bool,
    stage: str,
) -> None:
    staff = availability_staff
    day = f"2035-08-{10 + 2 * ('time', 'review', 'same').index(stage) + scripted}"
    child = _seed(staff, name="Sofia Sintética", operations=ALL_OPERATIONS)
    mother = _seed(staff, name="Sol Sintética", operations=ALL_OPERATIONS, day=day)
    grant = _seed_delegate_reads(staff, child, mother, operations=ALL_OPERATIONS)
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375, java_script_enabled=scripted) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, staff["clinic_a"], mother["code"])
        other = context.new_page()
        goto_settled(other, page.url)
        click_to_navigate(page.locator("#appointments-link"))
        _choose_day(page, day)
        if stage == "same":
            expect(page.locator("main")).to_contain_text("Sol Sintética")
        button = page.locator("[data-slot] button").first
        if stage == "review":
            click_to_navigate(button)
        other.locator("#portal-switch-grant").select_option(grant)
        click_to_navigate(other.locator("[data-portal-switch] button"))
        expect(other.locator("#patient-name")).to_have_text("Sofia Sintética")
        if stage == "time":
            _family_forms(page, renewal_base_url)
        if stage == "same":
            click_to_navigate(other.locator("#appointments-link"))
            _choose_day(other, day)
            page = other
            button = page.locator("[data-slot] button").first
        if stage != "review":
            click_to_navigate(button)
        if stage == "same":
            expect(page.locator("[data-review]")).to_contain_text("Sofia Sintética")
        if page.locator("[data-confirm]").count():
            _confirm(page)
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant',%s,true)",
                [staff["organization"]],
            )
            rows = conn.execute(
                "SELECT patient_id=%s FROM clinic_app.scheduling_appointment "
                "WHERE patient_id IN (%s,%s)",
                [child["patient"], child["patient"], mother["patient"]],
            ).fetchall()
        assert rows == ([(True,)] if stage == "same" else [])
        if stage == "same":
            expect(page.locator("[data-booking-result]")).to_contain_text(
                "Sofia Sintética"
            )
            _move_and_cancel(page)
        else:
            expect(page.get_by_role("alert")).to_contain_text("outra pessoa")
            expect(page.locator("main a[href='/patient/']")).to_be_visible()


def _late_visit_and_expiring_access(
    staff: dict[str, str], represented: dict[str, str], delegate: dict[str, str]
) -> str:
    """Tuesday at the clinic; already Wednesday in UTC and in the browser."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        slot = [
            staff["physician_a_id"],
            "2035-07-04T02:14:00Z",
            "2035-07-04T02:44:00Z",
        ]
        scope = [staff["organization"], staff["clinic_a"]]
        conn.execute(
            "INSERT INTO clinic_app.scheduling_availabilityblock "
            "(id,organization_id,clinic_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now())",
            [uuid4(), *scope, *slot, uuid4(), secrets.token_bytes(32)],
        )
        conn.execute(
            "INSERT INTO clinic_app.scheduling_appointment "
            "(id,organization_id,clinic_id,patient_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,status,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'scheduled',now(),now())",
            [
                uuid4(),
                *scope,
                represented["patient"],
                *slot,
                uuid4(),
                secrets.token_bytes(32),
            ],
        )
        deadline = conn.execute(
            "UPDATE clinic_app.intake_patientsession "
            "SET expires_at=now()+interval '10 minutes' WHERE patient_id=%s "
            "RETURNING to_char(expires_at AT TIME ZONE 'America/Sao_Paulo','HH24:MI')",
            [delegate["patient"]],
        ).fetchone()
    assert deadline is not None
    return str(deadline[0])


LONG_REPRESENTED_NAME: Final = (
    "Juliana Maria Carolina de Souza Fernandes Oliveira dos Santos"
)


def test_representative_sees_clinic_day_and_deadline_with_either_font(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    represented = _seed(staff, name=LONG_REPRESENTED_NAME, operations=ALL_OPERATIONS)
    delegate = _seed(staff, name="Sol", operations=ALL_OPERATIONS)
    grant = _seed_delegate_reads(
        staff, represented, delegate, operations=("booking", "enrollment_view")
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, 375) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, staff["clinic_a"], delegate["code"])
        deadline = _late_visit_and_expiring_access(staff, represented, delegate)
        page.locator("#portal-switch-grant").select_option(grant)
        click_to_navigate(page.locator("[data-portal-switch] button"))
        _check_late_visit(page, deadline, renewal_artifact_root, "standard")
        with browser.new_context(
            viewport={"width": 375, "height": 812},
            timezone_id="Asia/Tokyo",
            locale="pt-BR",
            service_workers="block",
            storage_state=context.storage_state(),
        ) as fallback:
            blocked: set[str] = set()

            def block_font(route: Route) -> None:
                blocked.add(route.request.url)
                route.abort()

            other = fallback.new_page()
            other.route("**/*.woff2", block_font)
            goto_settled(other, renewal_base_url + HOME_PATH)
            assert len(blocked) == 2
            _check_late_visit(other, deadline, renewal_artifact_root, "fallback")


def _check_late_visit(page: Page, deadline: str, root: Path, font: str) -> None:
    page.set_viewport_size({"width": 375, "height": 812})
    _capture(page, root, f"representative-deadline-{font}")
    assert_work_starts(page, budget=316)
    assert_reflows(page)
    visit = page.locator("[data-work-start][data-portal-next]")
    expect(visit.locator("time")).to_have_attribute("datetime", "2035-07-03T23:14")
    notice = page.locator("h1 + [data-portal-delegate]")
    for width, height in ((375, 812), (390, 844), (1280, 900)):
        page.set_viewport_size({"width": width, "height": height})
        assert assert_seen(page.locator("h1")) == ["Portal de Juliana"]
        assert_seen(notice)
        assert notice.evaluate("el => parseFloat(getComputedStyle(el).fontSize)") >= 16
        assert assert_seen(page.locator("#patient-name")) == [LONG_REPRESENTED_NAME]
        assert_seen(page.locator("[data-portal-switch] button"))
        expect(page.locator("#portal-switch-grant")).to_be_in_viewport(ratio=1)
        box = visit.bounding_box()
        assert box is not None
        assert box["y"] <= 316, (width, font, box)
        assert_seen(visit, "Terça, 3 de julho")
        assert assert_seen(visit.locator("time")) == ["23:14"]
        assert_seen(page.locator("main"), f"Seu acesso termina às {deadline}")


@pytest.mark.parametrize("width", ACCESS_LOG_WIDTHS)
def test_access_log_lists_delegate_reads_without_emergency_review(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff = availability_staff
    represented = _seed(
        staff,
        name=f"Paciente Sintética Representada {width}",
        operations=ALL_OPERATIONS,
    )
    delegate = _seed(
        staff,
        name=f"Responsável Sintético {width}",
        operations=("enrollment_view",),
    )
    grant = _seed_delegate_reads(staff, represented, delegate)
    browser = renewal_page.context.browser
    assert browser is not None
    with _context(browser, width) as context:
        page = context.new_page()
        errors = _watch_errors(page)
        _redeem(page, renewal_base_url, staff["clinic_a"], represented["code"])
        click_to_navigate(page.locator("#preferences-link"))
        log = page.get_by_role("link", name=gettext("Your emergency access log"))
        expect(log).to_have_attribute("href", ACCESS_LOG_PATH)
        click_to_navigate(log)
        assert page.url == renewal_base_url + ACCESS_LOG_PATH
        expect(page.locator("h1")).to_have_text(gettext("Your emergency access log"))
        expect(page.locator(".lede")).to_contain_text(
            gettext("Reads by a delegate acting for you are listed too.")
        )
        entries = page.locator('li[data-access-kind="delegate"]')
        expect(entries).to_have_count(2)
        # Newest first: the result read, then the clinical-record read.
        assert entries.evaluate_all(
            "(items) => items.map((item) => [item.dataset.recordType,"
            " item.dataset.delegateGrant])"
        ) == [["result", grant], ["clinical_record", grant]]
        expect(entries.nth(0)).to_contain_text(gettext("Delegate access"))
        expect(entries.nth(0)).to_contain_text(gettext("Result"))
        expect(entries.nth(1)).to_contain_text(gettext("Clinical record"))
        expect(entries.nth(0)).to_contain_text(gettext("Legal guardian of a minor"))
        # Delegate entries end at their time: no dangling review separator.
        assert all(
            not text.rstrip().endswith("/") for text in entries.all_inner_texts()
        )
        # Review status belongs to emergency access only.
        for status in (gettext("Review required"), gettext("Reviewed")):
            expect(entries.filter(has_text=status)).to_have_count(0)
        expect(
            page.get_by_text(gettext("No emergency access has been recorded."))
        ).to_have_count(0)
        _axe_clean(page, renewal_base_url, renewal_artifact_root, f"access-log-{width}")
        _capture(page, renewal_artifact_root, f"access-log-{width}")
        _no_browser_storage(page)
        assert errors == []
