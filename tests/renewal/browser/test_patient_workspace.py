"""Patient workspace on real clinic_app: vitals, provenance and native forms."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from itertools import combinations
from typing import TYPE_CHECKING, Final
from uuid import uuid4

import psycopg
import pytest
from apps.ehr.longitudinal_values import CODES
from django.utils.translation import gettext
from playwright.sync_api import expect

from renewal.browser._error_summary import (
    assert_links_reach_fields,
    assert_summary_leads_on,
)
from renewal.browser._first_viewport import (
    DESK,
    PHONE,
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
    settle_service_worker,
)
from renewal.browser._page_wait import evaluate_js
from renewal.browser._protected import encrypt
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import element_box, full_page_screenshot
from renewal.browser.patient_workspace_support import keyboard_section
from renewal.browser.patient_workspace_support import submit as _submit
from renewal.browser.patient_workspace_support import tab as _tab
from renewal.browser.specialty_accessibility import (
    test_specialty_pack_keyboard_announces_refusal_and_result,
    test_specialty_pack_zoom_and_reduced_motion,
)
from renewal.browser.specialty_packs_scenario import (
    filled_bmi,
    installed_pediatrics,
    test_specialty_immunization_uses_a_real_open_encounter,
    test_specialty_pack_growth_license_and_decimal_refusal,
    test_specialty_pack_native_and_responsive_controls,
    test_specialty_pack_offline_and_denial_states,
)
from renewal.browser.test_availability import _sign_in_physician, availability_staff
from renewal.browser.test_clinical_history import edit as edit_history
from renewal.browser.test_clinical_history import save as save_history
from renewal.browser.test_encounter import seed
from renewal.browser.test_retention import post_action
from renewal.browser.test_workspace_navigation import ALLOWED_SESSION_KEYS, STORAGE_JS

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from playwright.sync_api import Locator, Page, Route, ViewportSize

__all__ = (
    "availability_staff",
    "filled_bmi",
    "installed_pediatrics",
    "test_specialty_immunization_uses_a_real_open_encounter",
    "test_specialty_pack_growth_license_and_decimal_refusal",
    "test_specialty_pack_keyboard_announces_refusal_and_result",
    "test_specialty_pack_native_and_responsive_controls",
    "test_specialty_pack_offline_and_denial_states",
    "test_specialty_pack_zoom_and_reduced_motion",
)
# Synthetic text the journey renders (the patient seeded by
# test_questionnaires._seed, the reported medication); none may reach storage.
STORED_SENTINELS = ("Paciente Sintético Questionário", "Medicamento sintético 28")


def _patient(staff: dict[str, str], day: str) -> dict[str, str]:
    data = seed(staff, day)
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.identity_professionalregistration "
            "(id,organization_id,clinic_id,user_id,role,council,number,jurisdiction,"
            "synthetic,status,valid_from,valid_to) "
            "SELECT %s,%s,c.id,%s,'physician','CRM',%s,c.crm_uf,true,'regular',"
            "now()-interval '1 day',now()+interval '1 day' "
            "FROM clinic_app.identity_clinic c WHERE c.id=%s "
            "AND NOT EXISTS (SELECT 1 "
            "FROM clinic_app.identity_professionalregistration r "
            "WHERE r.clinic_id=c.id AND r.user_id=%s AND r.role='physician')",
            [
                str(uuid4()),
                staff["organization"],
                staff["physician_a_id"],
                encrypt(conn, "identity.registration.number", b"SINTETICO-0028"),
                staff["clinic_a"],
                staff["physician_a_id"],
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.identity_careteammembership "
            "(id,organization_id,clinic_id,patient_enrollment_id,user_id,role,"
            "valid_from,valid_to,revoked_at) "
            "VALUES (%s,%s,%s,%s,%s,'physician',now()-interval '1 day',"
            "now()+interval '1 day',NULL)",
            [
                str(uuid4()),
                staff["organization"],
                staff["clinic_a"],
                data["enrollment"],
                staff["physician_a_id"],
            ],
        )
    return data


def _offer_plans(staff: dict[str, str]) -> None:
    """Move the physician to workflow bundle v2 before they sign in.

    Care plans follow the workflow bundle (tasks.view), so the Plans section is
    offered only on a v2 membership. Any membership UPDATE revokes the user's
    live sessions (identity_membership_session_rejection), so suites that seed
    a patient mid-session through ``_patient`` must never reach this.
    """
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "UPDATE clinic_app.identity_userclinicrole SET workflow_bundle_version=2 "
            "WHERE clinic_id=%s AND user_id=%s",
            [staff["clinic_a"], staff["physician_a_id"]],
        )


@pytest.fixture
def specialty_patient(
    availability_staff: dict[str, str],
    request: pytest.FixtureRequest,
) -> tuple[dict[str, str], dict[str, str]]:
    return availability_staff, _patient(availability_staff, str(request.param))


def _capture(page: Page, root: Path, state: str) -> None:
    folder = root / "patient-workspace"
    folder.mkdir(mode=0o700, exist_ok=True)
    expect(page.locator('#patient-workspace[aria-busy="true"]')).to_have_count(0)
    field = page.locator('[name="vitals-temperature"]')
    if field.count():
        expect(field).to_be_enabled()
    page.evaluate(
        # A cancelled CSS transition is settled too, not an application error.
        "() => Promise.allSettled(document.getAnimations()"
        ".map(animation => animation.finished))"
    )
    full_page_screenshot(page, folder / f"{state}.png")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def _medication_review(page: Page) -> None:
    expect(page.locator('[name="medication-status"]')).to_have_value("unknown")
    for field, value in {
        "text": "Medicamento sintético 28",
        "dose_value": "5,0",
        "times_per_day": "2",
    }.items():
        page.locator(f'[name="medication-{field}"]').fill(value)
    page.locator('[name="medication-dose_unit"]').select_option("mg")
    page.locator('[name="medication-route"]').select_option("oral")
    _submit(page, page.locator('button[name="action"][value="medication"]'))
    row = page.locator("article.patient-workspace-row").filter(
        has_text="Medicamento sintético 28"
    )
    expect(row.locator('[data-provenance="reported"]')).to_be_visible()
    row.locator('[name="reviewed"]').check()
    row.locator('[name="status"]').select_option("active")
    _submit(page, row.locator('button[name="action"][value="reconcile"]'))
    expect(row.locator('[data-provenance="confirmed"]')).to_be_visible()


def _assert_private_storage(page: Page, data: dict[str, str]) -> None:
    """Only htmx's path key may stay: no history HTML, no clinical text (SD-8b)."""
    stored = evaluate_js(page, STORAGE_JS)
    assert "htmx-history-cache" not in stored["session"]
    assert stored["local"] == {}
    assert set(stored["session"]) <= ALLOWED_SESSION_KEYS
    kept = json.dumps(stored, ensure_ascii=False)
    for sentinel in (*STORED_SENTINELS, data["patient"], data["enrollment"]):
        assert sentinel not in kept


def _back_reloads_from_server(page: Page, url: str) -> None:
    """Back after a tab switch has no cached HTML: a whole new document loads."""
    evaluate_js(page, "() => { document.documentElement.dataset.beforeBack = '1'; }")
    # The document's own Back (engines.py, Session history). htmx answers the
    # same-document entry with location.reload(): await the reloaded document.
    with expect_document(page, url=url, new_document=True):
        evaluate_js(page, "() => { history.back(); }")
    # A cached snapshot or a fragment restore would keep this document.
    expect(page.locator("html[data-before-back]")).to_have_count(0)
    expect(page.locator(".site-header")).to_have_count(1)
    expect(page.locator("#patient-workspace-title")).to_be_visible()
    settle_service_worker(page)


def _vitals(page: Page, artifact_root: Path) -> None:
    _tab(page, "vitals")
    # Nothing recorded: one sentence, and no empty chart or picker beside it.
    expect(page.locator(".table-empty")).to_have_count(1)
    expect(page.locator("#vitals-trend, #trend-kind")).to_have_count(0)
    _capture(page, artifact_root, "vitals-empty")
    for name, value in {
        "temperature": "37,5",
        "weight": "70,0",
        "height": "175",
        "systolic_bp": "120",
        "diastolic_bp": "80",
        "heart_rate": "70",
        "respiratory_rate": "16",
        "spo2": "98",
    }.items():
        page.locator(f'[name="vitals-{name}"]').fill(value)
    _submit(page, page.locator('button[value="vitals"][name="action"]'))
    expect(page.locator('[data-observation-kind="temperature"]')).to_contain_text(
        "37,5"
    )
    expect(page.locator('[data-observation-kind="bmi"]')).to_contain_text("22,86")
    # Blood pressure leads; the person's own choice replaces it and stays.
    expect(page.locator("#trend-kind")).to_have_value("systolic_bp")
    expect(page.locator(".patient-workspace-newest dt")).to_have_count(2)
    page.locator("#trend-kind").select_option("temperature")
    _submit(page, page.locator('button[name="action"][value="filter"]'))
    expect(page.locator("#trend-kind")).to_have_value("temperature")
    expect(page.locator("#vitals-trend .chart-svg")).to_be_visible()
    expect(page.locator('[name="vitals-temperature"]')).to_be_enabled()
    page.locator("#vitals-trend details").evaluate("(node) => { node.open = true; }")
    expect(page.locator("#vitals-trend table")).to_contain_text("37,5")
    _capture(page, artifact_root, "vitals-desktop-light")
    page.set_viewport_size({"width": 390, "height": 844})
    _capture(page, artifact_root, "vitals-phone-light")
    page.locator("html").evaluate("(node) => node.setAttribute('data-theme', 'dark')")
    _capture(page, artifact_root, "vitals-phone-dark")
    page.set_viewport_size({"width": 1440, "height": 1000})
    _capture(page, artifact_root, "vitals-desktop-dark")
    page.locator("html").evaluate("(node) => node.setAttribute('data-theme', 'light')")
    page.locator('[name="observation-kind"]').select_option("temperature")
    page.locator('[name="observation-value"]').fill("37,5")
    page.locator('[name="observation-unit"]').select_option("kg")
    _submit(
        page, page.locator('button[name="action"][value="observation"]'), status=400
    )
    expect(page.locator('[role="alert"][data-focus-error]').first).to_be_visible()
    expect(page.locator("#trend-kind")).to_have_value("temperature")
    assert page.locator('[data-observation-kind="temperature"]').count() == 1
    _capture(page, artifact_root, "invalid-unit")


# Every section name, rendered in the select's own font, fits its text box
# (client width less padding and the native arrow's reserve).
OPTIONS_FIT_JS = """() => {
  const select = document.querySelector('#patient-workspace-section');
  const style = getComputedStyle(select);
  const context = document.createElement('canvas').getContext('2d');
  context.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
  const room = select.clientWidth - parseFloat(style.paddingLeft)
    - parseFloat(style.paddingRight) - 24;
  return [...select.options]
    .filter(option => context.measureText(option.text).width > room)
    .map(option => option.value);
}"""


def test_vitals_trend_invalid_unit_and_workspace_tabs(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    browser_report: dict[str, object],
) -> None:
    page, staff = renewal_page, availability_staff
    data = _patient(staff, "2038-06-12")
    _offer_plans(staff)
    _sign_in_physician(page, renewal_base_url, staff)
    url = f"{renewal_base_url}/ehr/clinics/{staff['clinic_a']}/patient-workspace/"
    assert (
        post_action(page, url, {"action": "open", "enrollment_id": data["enrollment"]})
        == 200
    )
    goto_settled(page, url)
    expect(page.locator("#patient-workspace-title")).to_be_visible()
    back = page.locator("#patient-workspace-back a")
    patients = f"/scheduling/clinics/{staff['clinic_a']}/my-patients/"
    _vitals(page, renewal_artifact_root)
    # No reply carries the way back: it stays through every swap, a refusal's too.
    expect(back).to_have_attribute("href", patients)
    check_page(page, renewal_base_url, renewal_artifact_root, "workspace-invalid-unit")
    for tab in (
        "medications",
        "timeline",
        "encounters",
        "documents",
        "forms",
        "overview",
    ):
        _tab(page, tab)
        expect(page.locator(f'button[name="tab"][value="{tab}"]')).to_have_attribute(
            "aria-current", "page"
        )
        expect(back).to_have_attribute("href", patients)
        assert_seen(back)
        _capture(page, renewal_artifact_root, f"{tab}-desktop")
        if tab == "medications":
            _medication_review(page)
            _capture(page, renewal_artifact_root, "medication-reconciled")
            check_page(
                page, renewal_base_url, renewal_artifact_root, "workspace-medications"
            )
    page.emulate_media(reduced_motion="reduce")
    for width in (640, 320):
        page.set_viewport_size({"width": width, "height": 900})
        _capture(page, renewal_artifact_root, f"reflow-{width}")
    # Phones switch sections with the select; no section widens the page.
    page.set_viewport_size({"width": 375, "height": 900})
    expect(page.locator(".patient-workspace-tabs")).to_be_hidden()
    for key in ("results", "plans", "messages"):
        select = page.locator("#patient-workspace-section")
        select.select_option(key)
        _submit(page, page.locator(".patient-workspace-select button[type=submit]"))
        expect(page.locator("#patient-workspace-section")).to_have_value(key)
        for width in (375, 320):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth"
            ), (key, width)
            assert page.evaluate(OPTIONS_FIT_JS) == [], (key, width)
    page.set_viewport_size({"width": 1280, "height": 900})
    page.locator("#patient-workspace-title").focus()
    with page.expect_response(
        lambda response: response.url == url and response.request.method == "POST"
    ) as shortcut:
        page.keyboard.press("g")
        page.keyboard.press("t")
    assert shortcut.value.status == 200
    expect(page.locator('button[name="tab"][value="timeline"]')).to_have_attribute(
        "aria-current", "page"
    )
    expect(page.locator("#patient-workspace-title")).to_be_focused()
    _capture(page, renewal_artifact_root, "keyboard-timeline")
    _tab(page, "overview")
    _assert_private_storage(page, data)
    _back_reloads_from_server(page, url)
    _assert_private_storage(page, data)
    browser_report["checks"] = [
        "exact-decimal-comma",
        "deterministic-bmi",
        "trend-table-alternative",
        "invalid-unit-refused",
        "htmx-tab-navigation",
        "paired-theme-responsive",
        "reported-medication-explicit-review",
        "keyboard-sequence-focus",
        "reflow-320-640",
        "reduced-motion",
        "no-history-html-in-storage",
        "back-reloads-from-server",
    ]
    check_page(
        page, renewal_base_url, renewal_artifact_root, "patient-workspace-overview"
    )


def test_workspace_native_without_javascript(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    browser_report: dict[str, object],
) -> None:
    staff = availability_staff
    data = _patient(staff, "2038-06-13")
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(java_script_enabled=False) as context:
        page = context.new_page()
        _sign_in_physician(page, renewal_base_url, staff)
        url = f"{renewal_base_url}/ehr/clinics/{staff['clinic_a']}/patient-workspace/"
        assert (
            post_action(
                page, url, {"action": "open", "enrollment_id": data["enrollment"]}
            )
            == 200
        )
        goto_settled(page, url)
        _tab(page, "vitals")
        page.locator('[name="vitals-temperature"]').fill("38,1")
        _submit(page, page.locator('button[name="action"][value="vitals"]'))
        row = page.locator('[data-observation-kind="temperature"]')
        expect(row).to_contain_text("38,1")
        full_page_screenshot(page, renewal_artifact_root / "native-vitals.png")
        # A review, and a section behind "Mais", need no script either.
        row.locator('[name="reviewed"]').check()
        click_to_navigate(row.locator('button[value="confirm_observation"]'))
        expect(row.locator('[data-provenance="confirmed"]')).to_be_visible()
        more = page.locator(".patient-workspace-more > summary")
        expect(more).to_have_text(gettext("More"))
        documents = page.locator('button[name="tab"][value="documents"]')
        expect(documents).to_be_hidden()
        more.click()
        expect(documents).to_be_visible()
        _submit(page, documents)
        expect(more).to_have_text(
            gettext("More: %(section)s") % {"section": gettext("Documents")}
        )
    browser_report["checks"] = [
        "javascript-disabled",
        "native-post",
        "decimal-comma",
        "native-review",
        "native-more",
    ]


Reading = tuple[str, str, str, timedelta]
HOUR: Final = timedelta(hours=1)
DAY: Final = timedelta(days=1)
# Every origin, a reference range and an answer in words, newest first.
MIXED: Final[tuple[Reading, ...]] = (
    ("systolic_bp", "148", "observed", HOUR),
    ("diastolic_bp", "92", "reported_by_patient", HOUR),
    ("pain_present", "unknown", "reported_by_patient", 2 * HOUR),
    ("heart_rate", "76", "ai_drafted", 3 * HOUR),
    ("bmi", "30.76", "imported", 4 * HOUR),
    ("diastolic_bp", "98", "observed", 150 * DAY),
    ("systolic_bp", "158", "observed", 150 * DAY),
)
# Three readings a day on some days, over two calendar years, with five-digit ticks.
LONG_TREND: Final[tuple[Reading, ...]] = tuple(
    ("weight", f"{102 - number % 6}.{number % 10}", "observed", age)
    for number, age in enumerate(
        day * 23 * DAY + hour * 5 * HOUR
        for day in range(19)
        for hour in range(3 if day % 6 == 0 else 1)
    )
)
# Each axis label on show: its size as painted, its box and the figure's.
AXIS_JS: Final = """() => {
  const figure = document.querySelector('#vitals-trend').getBoundingClientRect();
  // Engines disagree on checkVisibility and boxes inside a hidden SVG group.
  const shown = [...document.querySelectorAll('#vitals-trend .chart-svg text')]
    .filter((text) => getComputedStyle(text.parentElement).display !== 'none');
  return {
    drawings: new Set(shown.map((text) => text.parentElement)).size,
    figure: [figure.left, figure.top, figure.right, figure.bottom],
    texts: shown.map((text) => {
      const box = text.getBoundingClientRect();
      const size = parseFloat(getComputedStyle(text).fontSize);
      return {text: text.textContent, size: size * text.getScreenCTM().a,
        box: [box.left, box.top, box.right, box.bottom]};
    }),
  };
}"""


def _observe(
    staff: dict[str, str], data: dict[str, str], readings: Iterable[Reading]
) -> None:
    """Store readings of other days: the form itself only records the present."""
    # Noon in São Paulo: the three readings of a day stay on that day.
    anchor = datetime(2025, 12, 28, 15, tzinfo=UTC)
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        for kind, value, origin, age in readings:
            bounds = ("60", "100") if kind == "heart_rate" else (None, None)
            payload: dict[str, object] = {
                "value": value,
                "reference_low": bounds[0],
                "reference_high": bounds[1],
                "derived_from": [],
            }
            conn.execute(
                "INSERT INTO clinic_app.ehr_observation "
                "(id,organization_id,clinic_id,patient_id,performer_id,origin,"
                "provenance,revision,effective_at,created_at,code_set_version,kind,"
                "unit,value) VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s,%s,1,%s,%s,%s)",
                [
                    str(uuid4()),
                    staff["organization"],
                    staff["clinic_a"],
                    data["patient"],
                    staff["physician_a_id"],
                    origin,
                    origin,
                    anchor - age,
                    anchor - age,
                    kind,
                    CODES[kind].unit,
                    encrypt(
                        conn, "ehr.observation.value", json.dumps(payload).encode()
                    ),
                ],
            )


def _open_chart(
    page: Page,
    base: str,
    staff: dict[str, str],
    day: str,
    readings: Iterable[Reading] = (),
) -> dict[str, str]:
    """Sign the physician in and open a patient's chart on these readings."""
    data = _patient(staff, day)
    _offer_plans(staff)
    _observe(staff, data, readings)
    _sign_in_physician(page, base, staff)
    url = f"{base}/ehr/clinics/{staff['clinic_a']}/patient-workspace/"
    fields = {"action": "open", "enrollment_id": data["enrollment"]}
    assert post_action(page, url, fields) == 200
    goto_settled(page, url)
    return data


def _tab_to(page: Page, target: Locator) -> None:
    """Reach an element with the Tab key, from wherever the focus stands."""
    for _ in range(60):
        if target.evaluate("node => node === document.activeElement"):
            return
        page.keyboard.press("Tab")
    expect(target).to_be_focused()


def test_the_record_opens_on_its_vitals(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = renewal_page
    _open_chart(page, renewal_base_url, availability_staff, "2038-06-14", MIXED)
    newest = page.locator(".patient-workspace-newest > div")
    expect(newest).to_have_count(2)
    expect(newest.nth(0)).to_contain_text("148 mmHg")
    expect(newest.nth(1)).to_contain_text("92 mmHg")
    expect(newest.nth(1)).to_contain_text(gettext("Reported by patient"))
    expect(page.locator(".patient-workspace-older")).to_have_count(0)
    for size in (PHONE, DESK):
        page.set_viewport_size(size)
        assert_seen(newest)
        assert_seen(newest.locator("strong, time, .provenance"))
        _capture(page, renewal_artifact_root, f"opens-{size['width']}")
    # At a desk the whole trend stands on the first screen, named and with its axis.
    assert_seen(page.locator("#vitals-trend-title"))
    assert_seen(page.locator("#vitals-trend .chart-drawing--wide > text"))


def _give_names(
    staff: dict[str, str], data: dict[str, str], social: str, legal: str
) -> None:
    """Record both names as the registry does: one version and its receipt."""
    version = str(uuid4())
    owner = [staff["organization"], staff["clinic_a"], data["patient"]]
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientdemographics "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,version,source,"
            "social_name,legal_name,created_at) "
            "VALUES (%s,%s,%s,%s,%s,1,'staff_recorded',%s,%s,now())",
            [
                version,
                *owner,
                data["enrollment"],
                encrypt(
                    conn, "intake.patientdemographics.social_name", social.encode()
                ),
                encrypt(conn, "intake.patientdemographics.legal_name", legal.encode()),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_demographicscorrection "
            "(id,organization_id,clinic_id,patient_id,demographics_id,actor_id,"
            "actor_label,changed_fields,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'synthetic',%s,now())",
            [
                str(uuid4()),
                *owner,
                version,
                staff["physician_a_id"],
                json.dumps(["social_name", "legal_name"]),
            ],
        )


def _open_visit(
    page: Page, base: str, staff: dict[str, str], data: dict[str, str]
) -> str:
    """Start the booked visit, and return the address of the consultation."""
    encounter = f"{base}/ehr/clinics/{staff['clinic_a']}/encounter/"
    fields = {"action": "open", "appointment_id": data["appointment"]}
    assert post_action(page, encounter, fields) == 302
    return encounter


def _record_allergy(page: Page) -> None:
    """Record an allergy in the real form, from the open consultation."""
    click_to_navigate(page.locator('form[action$="/history/"] button[value="open"]'))
    edit_history(page, "allergy", "new")
    page.locator("#id_description").fill("Dipirona sintética")
    page.locator("#id_reason").fill("Relato sintético")
    save_history(page)
    expect(page.locator('[data-kind="allergy"]')).to_have_attribute(
        "data-state", "documented"
    )


def _check_first_screen(page: Page, *, fallback: bool = False) -> None:
    status = evaluate_js(
        page,
        "() => document.fonts.ready.then(fonts => Array.from(fonts, f => f.status))",
    )
    if fallback:
        assert "loaded" not in status
    else:
        assert status == ["loaded", "loaded"]
    budget = 316 if fallback else 312
    assert_work_starts(page, budget)
    assert_reflows(page)
    page.set_viewport_size({"width": 390, "height": 844})
    assert element_box(page.locator("[data-work-start]"))["y"] <= budget


@pytest.mark.parametrize(
    ("social", "day"),
    [("", "2038-06-24"), ("Ariel Albuquerque Cavalcanti", "2038-06-26")],
    ids=["one-name", "two-names-a-visit-and-an-allergy"],
)
def test_the_records_numbers_start_on_the_first_screen(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    social: str,
    day: str,
) -> None:
    page, staff = renewal_page, availability_staff
    data = _open_chart(page, renewal_base_url, staff, day, MIXED)
    if social:
        # The most that an ordinary patient's bar holds here.
        legal = "Marcelo Augusto Ribeiro Pinto de Oliveira"
        _give_names(staff, data, social, legal)
        goto_settled(page, _open_visit(page, renewal_base_url, staff, data))
        _record_allergy(page)
        record = f"/ehr/clinics/{staff['clinic_a']}/patient-workspace/"
        goto_settled(page, renewal_base_url + record)
        expect(page.locator(".patient-banner-name")).to_have_text(social)
        expect(page.locator(".patient-banner-legal")).to_be_visible()
        expect(page.locator(".patient-banner-legal")).to_contain_text(legal)
        flags = page.locator(".patient-banner-flags")
        expect(flags).to_contain_text("Alergia: Dipirona sintética")
        expect(flags).to_contain_text(gettext("Encounter in progress"))
        # The app's service worker could otherwise serve cached fonts past the route.
        browser = page.context.browser
        assert browser is not None
        with browser.new_context(
            service_workers="block", storage_state=page.context.storage_state()
        ) as context:
            fallback = context.new_page()
            blocked: set[str] = set()

            def block_font(route: Route) -> None:
                blocked.add(route.request.url)
                route.abort()

            fallback.route(re.compile(r"\.woff2"), block_font)
            goto_settled(fallback, page.url)
            assert len(blocked) == 2
            expect(fallback.locator(".patient-banner-legal")).to_contain_text(legal)
            _check_first_screen(fallback, fallback=True)
    _check_first_screen(page)


def _review(page: Page, kind: str) -> None:
    """Confirm the one reading of a kind: its button leaves, the form's own stays."""
    row = f'[data-observation-kind="{kind}"]'
    page.locator(f"{row} [name=reviewed]").check()
    confirm = f'{row} button[value="confirm_observation"]'
    stays = 'button[name="action"][value="vitals"]'
    _submit(page, page.locator(f"{confirm}, {stays}").first)


# How each value beside the trend is drawn: its box, its number, its time and source.
VALUES_JS: Final = """(nodes) => nodes.map((node) => {
  const look = (part) => {
    const box = part.getBoundingClientRect(), style = getComputedStyle(part);
    return {left: box.left, right: box.right, top: box.top, bottom: box.bottom,
      size: parseFloat(style.fontSize), color: style.color};
  };
  return {box: look(node), number: look(node.querySelector('strong')),
    time: look(node.querySelector('time')),
    source: look(node.querySelector('.provenance'))};
})"""


def test_two_moments_never_look_like_one_blood_pressure(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = renewal_page
    apart = (
        ("systolic_bp", "136", "reported_by_patient", HOUR),
        ("diastolic_bp", "82", "observed", 21 * DAY),
    )
    _open_chart(page, renewal_base_url, availability_staff, "2038-06-23", apart)
    newest = page.locator(".patient-workspace-newest > div")
    older = page.locator(".patient-workspace-older > div")
    expect(newest).to_have_count(1)
    expect(newest).to_contain_text("136 mmHg")
    expect(older).to_have_count(1)
    expect(older).to_contain_text("82 mmHg")
    expect(older).to_have_text(re.compile(rf"^\s*{gettext('Previous')}: \d+ de \w+ de"))
    for size, text in ((DESK, ""), (PHONE, ""), (DESK, "200%"), (PHONE, "200%")):
        page.set_viewport_size(size)
        page.locator("html").evaluate("(e, t) => { e.style.fontSize = t; }", text)
        [first], [second] = (side.evaluate_all(VALUES_JS) for side in (newest, older))
        label = (size["width"], text)
        body = page.locator("main").evaluate(
            "e => parseFloat(getComputedStyle(e).fontSize)"
        )
        # One reads the time with the number: the same ink, at least body size.
        assert first["time"]["color"] == first["number"]["color"], label
        assert first["time"]["size"] >= body, label
        # The other one is smaller, and stands below everything of the first.
        assert second["number"]["size"] < first["time"]["size"], label
        assert second["time"]["bottom"] <= second["number"]["top"], label
        assert first["box"]["bottom"] < second["box"]["top"], label
        _capture(page, renewal_artifact_root, f"two-moments-{size['width']}{text[:3]}")
    page.locator("html").evaluate("e => { e.style.fontSize = ''; }")
    page.set_viewport_size(DESK)
    # Reviewed, the green badge stays with the value it is about.
    _review(page, "diastolic_bp")
    _tab(page, "overview")
    expect(older.locator('[data-provenance="confirmed"]')).to_be_visible()
    expect(newest.locator('[data-provenance="reported"]')).to_be_visible()
    expect(newest.locator('[data-provenance="confirmed"]')).to_have_count(0)


def test_two_halves_of_one_moment_keep_their_own_source(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = renewal_page
    together = (
        ("systolic_bp", "136", "observed", HOUR),
        ("diastolic_bp", "82", "reported_by_patient", HOUR),
    )
    _open_chart(page, renewal_base_url, availability_staff, "2038-06-25", together)
    _review(page, "systolic_bp")
    _tab(page, "overview")
    newest = page.locator(".patient-workspace-newest > div")
    expect(newest).to_have_count(2)
    expect(newest.nth(0).locator('[data-provenance="confirmed"]')).to_be_visible()
    expect(newest.nth(1).locator('[data-provenance="reported"]')).to_be_visible()
    for size in (DESK, PHONE):
        page.set_viewport_size(size)
        first, second = newest.evaluate_all(VALUES_JS)
        # Side by side, each badge under its own number and clear of the other value.
        assert first["number"]["top"] == second["number"]["top"], size
        for value in (first, second):
            assert value["source"]["left"] == value["number"]["left"], size
            assert value["source"]["top"] >= value["time"]["bottom"] - 1, size
        assert first["source"]["right"] < second["number"]["left"], size
        _capture(page, renewal_artifact_root, f"one-moment-{size['width']}")


@pytest.mark.parametrize(
    ("script", "day"), [(True, "2038-06-21"), (False, "2038-06-22")], ids=["on", "off"]
)
def test_every_refusal_leads_to_its_summary_and_from_there_to_the_field(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    script: bool,
    day: str,
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(java_script_enabled=script, viewport=DESK) as context:
        page = context.new_page()
        _open_chart(page, renewal_base_url, availability_staff, day, MIXED)
        # A medication with three empty fields, and then with two.
        _tab(page, "medications")
        save = page.locator('button[name="action"][value="medication"]')
        text = page.locator('[name="medication-text"]')
        empty = [
            f"id_medication-{name}" for name in ("text", "dose_value", "times_per_day")
        ]
        _submit(page, save, status=400)
        assert_summary_leads_on(page, empty, text)
        assert_links_reach_fields(page, empty)
        text.fill("Medicamento sintético")
        _submit(page, save, status=400)
        assert_summary_leads_on(page, empty[1:], text)
        expect(text).to_have_value("Medicamento sintético")
        _tab(page, "vitals")
        assert "#" not in page.url
        save = page.locator('button[name="action"][value="observation"]')
        value = page.locator('[name="observation-value"]')
        first = page.locator('[name="observation-kind"]')
        for size in (DESK, PHONE):
            page.set_viewport_size(size)
            value.fill("")
            _submit(page, save, status=400)
            assert_summary_leads_on(page, ["id_observation-value"], first)
            assert_links_reach_fields(page, ["id_observation-value"])
            assert page.url.endswith("#id_observation-value")
            # Refused again, for another reason: back to the summary, not to the field.
            value.fill("37,5")
            page.locator('[name="observation-unit"]').select_option("kg")
            _submit(page, save, status=400)
            assert_summary_leads_on(page, [], first)
            expect(page.locator("[data-focus-error]")).to_have_text(
                gettext("Choose a valid unit for this observation.")
            )
            expect(value).to_have_value("37,5")


def _axis(page: Page, size: ViewportSize, text: str, zoom: str) -> None:
    page.set_viewport_size(size)
    evaluate_js(
        page,
        "([text, zoom]) => { const root = document.documentElement.style;"
        " root.fontSize = text; root.zoom = zoom; }",
        [text, zoom],
    )
    axis = evaluate_js(page, AXIS_JS)
    label = (size["width"], text, zoom)
    assert axis["drawings"] == 1, label
    assert len(axis["texts"]) >= 6, label
    left, top, right, bottom = axis["figure"]
    scale = (2 if text else 1) * (2 if zoom else 1)
    for item in axis["texts"]:
        assert 11.99 <= item["size"] <= 14 * scale, (label, item)
        box = item["box"]
        assert left <= box[0] < box[2] <= right, (label, item)
        assert top <= box[1] < box[3] <= bottom, (label, item)
    for one, other in combinations(axis["texts"], 2):
        a, b = one["box"], other["box"]
        assert not (
            min(a[2], b[2]) - max(a[0], b[0]) > 0
            and min(a[3], b[3]) - max(a[1], b[1]) > 0
        ), (label, one, other)


def test_the_trends_labels_keep_their_size_and_never_touch(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = renewal_page
    _open_chart(page, renewal_base_url, availability_staff, "2038-06-15", LONG_TREND)
    expect(page.locator("#trend-kind")).to_have_value("weight")
    for width in (320, 375, 390, 768, 1024, 1280, 1440):
        _axis(page, {"width": width, "height": 900}, "", "")
        if width in {375, 1280}:
            _capture(page, renewal_artifact_root, f"long-trend-{width}")
    for width in (320, 375, 390, 1280):
        _axis(page, {"width": width, "height": 900}, "200%", "")
    _axis(page, DESK, "", "2")


def test_a_record_is_one_line_at_a_desk_and_whole_on_a_phone(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = renewal_page
    _open_chart(page, renewal_base_url, availability_staff, "2038-06-16", MIXED)
    region = page.locator(".patient-workspace-observations")
    rows = region.locator("tbody tr")
    expect(rows).to_have_count(len(MIXED))
    for width in (1440, 1280, 1024, 768, 390, 375, 320):
        page.set_viewport_size({"width": width, "height": 900})
        assert region.evaluate("e => e.scrollWidth <= e.clientWidth"), width
        for row in rows.all():
            row.evaluate("e => e.scrollIntoView({block: 'center'})")
            assert_seen(row.locator("th, .observation-value, time, .provenance"))
            assert_seen(row.locator("label, [name=reviewed]"))
            assert_seen(row.locator("button"), only=gettext("Confirm observation"))
            check = element_box(row.locator("label"))
            button = element_box(row.locator("button"))
            # The checkbox and its button share one line of 44px.
            assert check["height"] >= 44, width
            assert button["height"] >= 44, width
            middles = [box["y"] + box["height"] / 2 for box in (check, button)]
            assert abs(middles[0] - middles[1]) <= 1, width
            name, value = (
                element_box(row.locator(cell)) for cell in ("th", ".observation-value")
            )
            assert name["y"] < value["y"] + value["height"], width
            assert value["y"] < name["y"] + name["height"], width
        plain = element_box(rows.first)["height"]
        assert plain <= (57 if width >= 768 else 133), (width, plain)
        _capture(page, renewal_artifact_root, f"records-{width}")
    check_page(page, renewal_base_url, renewal_artifact_root, "workspace-records-320")


def test_more_opens_in_place_and_every_shortcut_opens_its_section(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = renewal_page
    _open_chart(page, renewal_base_url, availability_staff, "2038-06-17", MIXED)
    page.set_viewport_size(DESK)
    row = page.locator(".patient-workspace-tabs > form button, .patient-workspace-more")
    more = page.locator(".patient-workspace-more > summary")
    inside = page.locator(".patient-workspace-more button")
    caps = page.locator(".patient-workspace-tabs > form .patient-workspace-key")
    chart = page.locator("#vitals-trend")
    expect(inside).to_have_count(5)
    expect(inside.first).to_be_hidden()
    expect(caps.first).to_be_hidden()
    places = """nodes => nodes.map(node => node.getBoundingClientRect())
      .map(box => [box.left, box.top + scrollY])"""
    before = row.evaluate_all(places)
    _tab_to(page, page.locator(".page-head a"))
    expect(caps.first).to_be_hidden()
    page.keyboard.press("Tab")
    expect(page.locator(".patient-workspace-tabs > form button").first).to_be_focused()
    assert_seen(caps)
    assert row.evaluate_all(places) == before
    below = element_box(chart)["y"]
    more.click()
    expect(inside.first).to_be_visible()
    # It opens under the row: no tab moves, and the page makes room for it.
    assert row.evaluate_all(places) == before
    assert_seen(inside)
    assert element_box(chart)["y"] >= below + 44
    _capture(page, renewal_artifact_root, "more-open")
    check_page(page, renewal_base_url, renewal_artifact_root, "workspace-more-open")
    names = {
        button.get_attribute("value"): button.evaluate(
            "node => node.firstChild.textContent.trim()"
        )
        for button in inside.all()
    }
    keys = {
        str(button.get_attribute("data-workspace-key")): str(
            button.get_attribute("value")
        )
        for button in page.locator("[data-workspace-key]").all()
    }
    assert sorted(keys) == sorted("cdefmoprstv")
    # Vitals, then the overview: from the end of one long section into another, while
    # the title still has the focus.
    order = {"vitals": 0, "overview": 1}
    for key, section in sorted(keys.items(), key=lambda item: order.get(item[1], 2)):
        render = page.locator("#patient-workspace")
        old = render.get_attribute("data-workspace-render") or ""
        # Also from the end of a long section, where the title keeps the focus.
        evaluate_js(page, "() => scrollTo({top: 1e5, behavior: 'instant'})")
        page.keyboard.type(f"g{key}")
        expect(render).not_to_have_attribute("data-workspace-render", old)
        current = page.locator(f'button[name="tab"][value="{section}"]')
        expect(current).to_have_attribute("aria-current", "page")
        expect(page.locator("#patient-workspace-title")).to_be_focused()
        named = (
            gettext("More: %(section)s") % {"section": names[section]}
            if section in names
            else gettext("More")
        )
        expect(more).to_have_text(named)
        assert_seen(page.locator("#patient-workspace-title"))
        assert_seen(more)


# Each control of the opened "Mais" list, and each shortcut cap in sight, that lies
# over a word of a section name in the row of tabs: its words and the two boxes.
OVER_THE_NAMES_JS: Final = """(nav) => {
  const box = ({left, top, right, bottom}) =>
    [left, top, right, bottom].map(Math.round);
  const words = [];
  for (const name of nav.querySelectorAll(':scope > form > button')) {
    const texts = document.createTreeWalker(name, NodeFilter.SHOW_TEXT);
    while (texts.nextNode()) {
      const {currentNode} = texts;
      if (!currentNode.data.trim()
        || currentNode.parentElement.closest('.patient-workspace-key')) continue;
      const range = document.createRange();
      range.selectNodeContents(currentNode);
      words.push(...Array.from(range.getClientRects()).filter(({width}) => width > 1));
    }
  }
  const covers = Array.from(nav.querySelectorAll(
    '.patient-workspace-more-tabs button, .patient-workspace-key'))
    .filter((item) => item.checkVisibility(
      {opacityProperty: true, visibilityProperty: true}));
  return covers.flatMap((item) => {
    const cover = item.getBoundingClientRect();
    return words.filter((word) => word.left < cover.right - 0.5
      && cover.left < word.right - 0.5 && word.top < cover.bottom - 0.5
      && cover.top < word.bottom - 0.5)
      .map((word) => [item.textContent.trim(), box(cover), box(word)]);
  });
}"""


@pytest.mark.parametrize(
    ("width", "day"), [(1208, "2038-06-27"), (1280, "2038-06-28")], ids=["1208", "1280"]
)
def test_a_named_more_stands_under_the_tabs_and_covers_none_of_their_words(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    width: int,
    day: str,
) -> None:
    page = renewal_page
    _open_chart(page, renewal_base_url, availability_staff, day, MIXED)
    page.set_viewport_size({"width": width, "height": 900})
    # The longest name that "Mais" takes: it is more than three times as wide.
    _tab(page, "specialty")
    nav = page.locator(".patient-workspace-tabs")
    names = nav.locator(":scope > form > button")
    more = nav.locator(".patient-workspace-more > summary")
    inside = nav.locator(".patient-workspace-more button")
    expect(more).to_have_attribute("aria-current", "true")
    _tab_to(page, more)
    page.keyboard.press("Space")
    expect(inside).to_have_count(5)
    expect(inside.first).to_be_visible()
    # To the section on show, the last of the list: every cap is in sight by then.
    for control in inside.all():
        page.keyboard.press("Tab")
        expect(control).to_be_focused()
    expect(inside.last).to_have_attribute("aria-current", "page")
    expect(nav.locator(".patient-workspace-key").first).to_be_visible()
    assert evaluate_js(nav, OVER_THE_NAMES_JS) == []
    # As before: no name is taller than its 44px, and the named list stands on a line
    # of its own.
    tabs = [element_box(name) for name in names.all()]
    assert max(box["height"] for box in tabs) <= 44
    under = max(box["y"] + box["height"] for box in tabs)
    assert element_box(more)["y"] >= under
    assert min(element_box(control)["y"] for control in inside.all()) >= under


@pytest.mark.parametrize(
    ("width", "day"), [(1280, "2038-06-18"), (375, "2038-06-19")], ids=["desk", "phone"]
)
def test_every_section_opens_with_the_keyboard_alone(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    width: int,
    day: str,
) -> None:
    page = renewal_page
    page.set_viewport_size({"width": width, "height": 900})
    _open_chart(page, renewal_base_url, availability_staff, day)
    for key in ("documents", "vitals", "specialty"):
        keyboard_section(page, key, width)
    if width == 1280:
        _tab_to(page, page.locator(".patient-workspace-more > summary"))
        page.keyboard.press("Space")
        _tab_to(page, page.locator('button[name="tab"][value="forms"]'))
        page.keyboard.press("Shift+Tab")
        expect(page.locator('button[name="tab"][value="plans"]')).to_be_focused()


# Texts that a badge covers, in the prescription's own part of the page.
COVERED_JS: Final = """() => {
  const boxes = (node) => { const range = document.createRange();
    range.selectNodeContents(node); return [...range.getClientRects()]; };
  const texts = []; const all = document.createTreeWalker(
    document.querySelector('.rx-shell'), NodeFilter.SHOW_TEXT);
  while (all.nextNode()) if (all.currentNode.data.trim()
    && all.currentNode.parentElement.checkVisibility()) texts.push(all.currentNode);
  return [...document.querySelectorAll('.rx-shell .badge')].flatMap((badge) => {
    const own = badge.getBoundingClientRect();
    return texts.filter((text) => !badge.contains(text)).flatMap((text) =>
      boxes(text).filter((box) => box.width > 1
        && Math.min(box.right, own.right) - Math.max(box.left, own.left) > 0
        && Math.min(box.bottom, own.bottom) - Math.max(box.top, own.top) > 0)
      .map(() => badge.textContent.trim() + ' over ' + text.data.trim()));
  });
}"""


def test_the_prescriptions_facts_stand_clear_and_its_title_stands_high(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page, staff = renewal_page, availability_staff
    data = _open_chart(page, renewal_base_url, staff, "2038-06-20")
    goto_settled(page, _open_visit(page, renewal_base_url, staff, data))
    click_to_navigate(page.get_by_role("button", name="Prescrever"))
    identity = page.locator(
        ".patient-banner-name, .patient-banner-meta, .patient-banner-flags .badge"
    )
    # Name, age, the allergy assessment and the open visit.
    expect(identity).to_have_count(4)
    facts = page.locator(".rx-context dd")
    expect(facts).to_have_count(4)
    for width in (1440, 1280, 1024, 768, 375, 320):
        page.set_viewport_size({"width": width, "height": 900})
        assert evaluate_js(page, COVERED_JS) == [], width
        assert not any(text.rstrip().endswith("·") for text in facts.all_inner_texts())
        if width >= 1024:
            title = element_box(page.locator("#prescription-title"))
            assert title["y"] <= 112, (width, title)
            assert_seen(identity)
        full_page_screenshot(page, renewal_artifact_root / f"facts-{width}.png")
    assert_reflows(page)
