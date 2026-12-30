"""Real clinic_app proof: SOAP saves, stale edits, denial and storage failure."""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from django.contrib.auth.hashers import make_password
from django.utils.translation import gettext as _
from ops.testing.process_helpers import run_process
from playwright.sync_api import expect
from psycopg.types.json import Jsonb

from renewal.browser._fixture_secrets import lock_dsn, new_totp_key
from renewal.browser._navigation import (
    click_to_navigate,
    go_back_settled,
    goto_settled,
    reload_settled,
)
from renewal.browser._page_wait import evaluate_js
from renewal.browser._protected import decrypt, encrypt
from renewal.browser._totp_devices import seed_totp_device
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import element_box, full_page_screenshot, new_context
from renewal.browser.support_managers import seed_ai_admin
from renewal.browser.test_availability import (
    _sign_in_physician,
    _sign_in_receptionist,
    availability_staff,
)
from renewal.browser.test_questionnaires import _seed as seed_patient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from playwright.sync_api import Browser, Locator, Page, Response, Route

__all__ = ("availability_staff",)
FIELDS = ("subjective", "objective", "assessment", "plan")
DAYS = {1280: "2035-06-02", 768: "2035-06-03", 375: "2035-06-04"}
MIN_TARGET_PX = 44
TARGET_WIDTHS = (320, 375, 1280)
# The regions this todo added or rewired: the autosave form, the lock and
# compare panels, and the episode and unscheduled panels.
OWNED_REGIONS = (
    "#soap-form",
    "#lock-panel",
    "#conflict-panel",
    "#episode-panel",
    "#unscheduled-panel",
)
OWNED_CONTROLS = ", ".join(
    f"{region} :is(a[href], button, input:not([type=hidden]), select, textarea)"
    for region in OWNED_REGIONS
)
# Names a control for a failure message without any typed content.
CONTROL_NAME_JS = """(node) => node.tagName.toLowerCase()
  + (node.id ? '#' + node.id : '')
  + (node.name ? '[name=' + node.name + ']' : '')
  + (node.type === 'radio' || node.tagName === 'BUTTON'
    ? '[value=' + node.value + ']' : '')"""


def seed(
    staff: dict[str, str], day: str, *, patient: dict[str, str] | None = None
) -> dict[str, str]:
    data = seed_patient(staff) if patient is None else patient.copy()
    data.update(appointment=str(uuid4()), specialty=str(uuid4()))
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
                str(uuid4()),
                staff["organization"],
                staff["clinic_a"],
                staff["physician_a_id"],
                f"{day}T12:00:00Z",
                f"{day}T13:00:00Z",
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.scheduling_appointment "
            "(id,organization_id,clinic_id,patient_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,status,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'scheduled',now(),now())",
            [
                data["appointment"],
                staff["organization"],
                staff["clinic_a"],
                data["patient"],
                staff["physician_a_id"],
                f"{day}T12:00:00Z",
                f"{day}T13:00:00Z",
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
        # Lifecycle v2 (D-9): encounters open only after arrival; the booked
        # physician (appointment.move_own, own schedule) records it.
        conn.execute(
            "SELECT set_config('app.current_user_id', %s, true)",
            [staff["physician_a_id"]],
        )
        conn.execute(
            "UPDATE clinic_app.scheduling_appointment SET status='arrived' WHERE id=%s",
            [data["appointment"]],
        )
        conn.execute(
            "INSERT INTO clinic_app.ehr_specialtytemplate "
            "(id,organization_id,clinic_id,key,version,title,prompts,created_at) "
            "VALUES (%s,%s,%s,%s,1,'Clínica geral',%s,now())",
            [
                data["specialty"],
                staff["organization"],
                staff["clinic_a"],
                data["specialty"],
                Jsonb(
                    dict(
                        zip(
                            FIELDS,
                            (
                                "Relato do paciente",
                                "Achados observados",
                                "Avaliação do médico",
                                "Plano registrado pelo médico",
                            ),
                            strict=True,
                        )
                    )
                ),
            ],
        )
    return data


def capture(page: Page, root: Path, state: str, width: int) -> None:
    folder = root / "encounter"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}-{width}.png")
    assert evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth")


def pointer_target(control: Locator) -> Locator:
    """The element a pointer operates ``control`` through.

    A segmented option's radio is a transparent overlay inside the 1 px border
    of the ``label.segmented-option`` that wraps it: that label is the visible,
    clickable segment, which the primitives suite measures too. Every other
    owned control is its own target.
    """
    segment = control.locator(
        "xpath=ancestor::label[contains(concat(' ', normalize-space(@class), ' '),"
        " ' segmented-option ')][1]"
    )
    return segment if segment.count() else control


@dataclass
class Audit:
    """Axe and the owned controls' targets at 320, 375, 1280 px, per scene state.

    Each call checks the page as it is now with ``check_page`` (axe-core is
    injected once per document; with ``paused_clock`` it settles one paused
    clock millisecond at a time, so no later page timer fires), then measures
    every visible owned control's ``pointer_target`` at each width. Only the
    viewport changes between the target checks, and it is restored afterwards.
    No axe rule, region or control is exempt; ``controls`` is False only for a
    state that renders no owned control. Results are kept for the report.
    """

    base: str
    root: Path
    results: list[dict[str, object]]

    def __call__(
        self,
        page: Page,
        state: str,
        *,
        controls: bool = True,
        paused_clock: bool = False,
    ) -> None:
        axe = check_page(
            page, self.base, self.root, f"encounter-{state}", paused_clock=paused_clock
        )
        viewport = page.viewport_size
        assert viewport is not None
        counts: dict[str, int] = {}
        try:
            for width in TARGET_WIDTHS:
                page.set_viewport_size({"width": width, "height": viewport["height"]})
                visible = [
                    control
                    for control in page.locator(OWNED_CONTROLS).all()
                    if control.is_visible()
                ]
                assert bool(visible) is controls, (state, width, len(visible))
                small: list[tuple[str, float, float]] = []
                for control in visible:
                    box = element_box(pointer_target(control))
                    if min(box["width"], box["height"]) < MIN_TARGET_PX:
                        name = str(control.evaluate(CONTROL_NAME_JS))
                        small.append((name, box["width"], box["height"]))
                assert small == [], (state, width, small)
                counts[str(width)] = len(visible)
        finally:
            page.set_viewport_size(viewport)
        self.results.append({"state": state, "axe": axe, "controls": counts})


def press(page: Page, action: str) -> None:
    click_to_navigate(page.locator(f'button[value="{action}"]').first)


def press_in_view(page: Page, action: str) -> None:
    """``press`` for a button far outside the viewport (see click_when_hittable)."""
    click_to_navigate(page.locator(f'button[value="{action}"]').first, hittable=True)


def cds_fixture(
    patch: pytest.MonkeyPatch, dsn: str, *arguments: str
) -> dict[str, object]:
    """Owner setup and clinic_app execution stay in separate bounded processes."""
    with patch.context() as local:
        for name, value in {
            "APP_DATABASE_URL": dsn,
            "LOCKS_DATABASE_URL": lock_dsn(),
            "DJANGO_SETTINGS_MODULE": "config.settings.base",
            "CLINIC_DATA_MODE": "synthetic",
            "CELERY_BROKER_URL": "memory://",
            "PYTHONPATH": os.pathsep.join((".", "tests")),
        }.items():
            local.setenv(name, value)
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(
                run_process,
                (
                    sys.executable,
                    "-c",
                    "import django; django.setup(); "
                    "from renewal.decision_support_fixture import main; main()",
                    *arguments,
                ),
                timeout_seconds=60,
            ).result()
    assert result.returncode == 0, result.stderr
    data: dict[str, object] = json.loads(result.stdout)
    return data


def cds_operation(staff: dict[str, str], invocation: str) -> str:
    """Fixture-side lookup only; execution explicitly assumes clinic_app."""
    with psycopg.connect(staff["dsn"]) as owner:
        owner.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        row = owner.execute(
            "SELECT operation_id FROM clinic_app.ai_aiinvocation WHERE id=%s",
            [invocation],
        ).fetchone()
    assert row is not None
    assert row[0] is not None
    return str(row[0])


def cds_failure_scenes(
    page: Page,
    staff: dict[str, str],
    patch: pytest.MonkeyPatch,
    *,
    root: Path,
    encounter_url: str,
) -> None:
    """Reject fabricated citations and unavailable references on the real surface."""
    page.locator("#cds-opt-in").check()
    click_to_navigate(page.get_by_role("button", name=_("Request evidence review")))
    invocation = page.locator('input[name="invocation_id"]').input_value()
    assert (
        cds_fixture(patch, staff["dsn"], "fabricate", cds_operation(staff, invocation))[
            "status"
        ]
        == "failed"
    )
    click_to_navigate(page.get_by_role("button", name=_("Refresh considerations")))
    expect(page.locator("#decision-support-panel")).to_have_attribute(
        "data-cds-state", "unavailable"
    )
    expect(page.locator("[data-cds-reference]")).to_have_count(0)
    capture(page, root, "cds-fabricated-dropped", 320)
    goto_settled(page, encounter_url)
    assert (
        cds_fixture(patch, staff["dsn"], "catalog-down", staff["clinic_a"])["status"]
        == "unavailable"
    )
    page.locator("#cds-opt-in").check()
    click_to_navigate(page.get_by_role("button", name=_("Request evidence review")))
    expect(page.locator("#decision-support-panel")).to_have_attribute(
        "data-cds-state", "unavailable"
    )
    expect(page.locator("[data-cds-fact]")).to_have_count(0)
    capture(page, root, "cds-catalog-unavailable", 320)


@pytest.fixture(params=[False, True], ids=["native", "scripted-a11y"])
def cds_browser(
    request: pytest.FixtureRequest, renewal_page: Page
) -> tuple[Browser, bool]:
    browser = renewal_page.context.browser
    assert browser is not None
    return browser, bool(request.param)


def test_decision_support_native_opt_in_sources_refusal_and_fabricated_citation(
    cds_browser: tuple[Browser, bool],
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser, javascript = cds_browser
    staff = availability_staff
    day = "2042-06-21" if javascript else "2042-06-20"
    data = seed(staff, day)
    scene_root = renewal_artifact_root / (
        "cds-scripted" if javascript else "cds-native"
    )
    scene_root.mkdir(mode=0o700)
    with browser.new_context(locale="pt-BR", java_script_enabled=javascript) as context:
        page = context.new_page()
        _sign_in_physician(page, renewal_base_url, staff)
        goto_settled(
            page,
            f"{renewal_base_url}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{day}/1/",
        )
        press(page, "open")
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        encounter = page.locator("[data-encounter]").get_attribute("data-encounter")
        version = page.locator("[data-version]").get_attribute("data-version")
        assert encounter
        assert version
        original = stored(staff, version)
        expect(page.locator("#decision-support-panel")).to_have_attribute(
            "data-cds-state", "unavailable"
        )
        expect(page.locator("#cds-opt-in")).to_have_count(0)
        administrator = seed_ai_admin(staff, "light")
        assert (
            cds_fixture(
                monkeypatch,
                staff["dsn"],
                "seed",
                administrator["id"],
                staff["physician_a_id"],
                staff["clinic_a"],
                staff["organization"],
                encounter,
                staff["receptionist_id"],
            )["status"]
            == "seeded"
        )
        url = f"{renewal_base_url}/ehr/clinics/{staff['clinic_a']}/encounter/"
        goto_settled(page, url)
        expect(page.locator("#cds-opt-in")).not_to_be_checked()
        page.locator("#cds-opt-in").check()
        click_to_navigate(page.get_by_role("button", name=_("Request evidence review")))
        expect(page.locator("[data-cds-pending]")).to_be_visible()
        invocation = page.locator('input[name="invocation_id"]').input_value()
        assert (
            cds_fixture(
                monkeypatch, staff["dsn"], "execute", cds_operation(staff, invocation)
            )["status"]
            == "succeeded"
        )
        click_to_navigate(page.get_by_role("button", name=_("Refresh considerations")))
        expect(page.locator("#decision-support-panel")).to_have_attribute(
            "data-cds-state", "ready"
        )
        expect(
            page.locator('[data-cds-reference="synthetic-evidence-review"]')
        ).to_be_visible()
        expect(page.locator("[data-cds-fact]")).to_be_visible()
        expect(page.locator("#cds-opt-in")).not_to_be_checked()
        for width in (1280, 375, 320):
            page.set_viewport_size({"width": width, "height": 900})
            capture(page, scene_root, "cds-ready", width)
            if javascript:
                check_page(page, renewal_base_url, scene_root, f"cds-ready-{width}")
        full_page_screenshot(page, scene_root / "cds.png")
        click_to_navigate(page.get_by_role("button", name=_("Reject consideration")))
        expect(page.locator("[data-cds-decision]")).to_have_attribute(
            "data-cds-decision", "rejected"
        )
        assert stored(staff, version) == original
        cds_failure_scenes(page, staff, monkeypatch, root=scene_root, encounter_url=url)
        click_to_navigate(page.get_by_role("link", name=_("Return to the encounter")))
        expect(page.locator("#soap-form")).to_be_visible()
        assert stored(staff, version) == original


def stored(staff: dict[str, str], version: str) -> tuple[int, str]:
    """Return (revision, subjective) with the envelope decrypted in-database."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT revision,content FROM clinic_app.ehr_clinicaldocumentversion "
            "WHERE id=%s",
            [version],
        ).fetchone()
        assert row is not None
        plaintext = decrypt(
            conn,
            "ehr.clinicaldocumentversion.content",
            bytes(row[1]) if row[1] is not None else None,
        )
        subjective = (
            str(json.loads(plaintext)["subjective"]) if plaintext is not None else ""
        )
        return row[0], subjective


def failed_save(
    page: Page, staff: dict[str, str], root: Path, width: int, version: str
) -> None:
    # A task-owned NOT VALID check rejects a real database UPDATE. No production
    # failure flag or mocked response can bypass the real transaction rollback.
    # The check targets ``content``: every draft save writes that column, so the
    # UPDATE itself is rejected and the stored row is provably untouched.
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "ALTER TABLE clinic_app.ehr_clinicaldocumentversion "
            "ADD CONSTRAINT task21_failure "
            "CHECK (content IS NULL) NOT VALID"
        )
    try:
        page.locator("#id_subjective").fill("Falha sintética")
        with page.expect_response(lambda r: r.request.method == "POST") as response:
            press(page, "save")
        assert response.value.status == 503
        expect(page.locator("#save-state")).to_have_attribute("data-state", "unsaved")
        expect(page.locator("#id_subjective")).to_have_value("Falha sintética")
        assert stored(staff, version) == (2, "Relato sintético salvo")
        capture(page, root, "failed-save-retained", width)
    finally:
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "ALTER TABLE clinic_app.ehr_clinicaldocumentversion "
                "DROP CONSTRAINT task21_failure"
            )


def edit_and_reload(page: Page, staff: dict[str, str], root: Path, width: int) -> str:
    version = page.locator("[data-version]").get_attribute("data-version")
    assert version is not None
    expect(page.locator("[data-template-version]")).to_have_attribute(
        "data-template-version", "1"
    )
    capture(page, root, "draft", width)
    second = page.context.new_page()
    goto_settled(second, page.url)
    for field in FIELDS:
        page.locator(f"#id_{field}").fill(
            "Relato sintético salvo"
            if field == "subjective"
            else f"Registro sintético {field}"
        )
    expect(page.locator("#save-state")).to_have_attribute("data-state", "unsaved")
    capture(page, root, "unsaved", width)
    # Pause native submission exactly once after the product's submit listener.
    page.evaluate("""document.querySelector('#soap-form').addEventListener(
        'submit', event => event.preventDefault(), {once: true})""")
    page.locator('button[value="save"]').click()
    expect(page.locator("#save-state")).to_have_attribute("data-state", "saving")
    capture(page, root, "saving", width)
    press(page, "save")
    expect(page.locator("#save-state")).to_have_attribute("data-state", "saved")
    capture(page, root, "saved", width)
    reload_settled(page)
    expect(page.locator("#id_subjective")).to_have_value("Relato sintético salvo")
    expect(page.locator("[data-version]")).to_have_attribute("data-version", version)
    assert stored(staff, version) == (2, "Relato sintético salvo")
    capture(page, root, "reloaded", width)
    second.locator("#id_subjective").fill("Edição antiga não salva")
    with second.expect_response(lambda r: r.request.method == "POST") as stale:
        press(second, "save")
    assert stale.value.status == 409
    expect(second.locator("#id_subjective")).to_have_value("Edição antiga não salva")
    # Plan item 27: a stale save now opens the conflict compare (nothing written).
    expect(second.locator("#save-state")).to_have_attribute("data-state", "conflict")
    expect(second.locator("#conflict-panel")).to_be_visible()
    capture(second, root, "stale-retained", width)
    second.close()
    return version


def check_reflow(page: Page, root: Path) -> None:
    page.set_viewport_size({"width": 320, "height": 900})
    page.emulate_media(forced_colors="active", reduced_motion="reduce")
    capture(page, root, "forced-colors-reflow", 320)
    page.emulate_media(forced_colors="none")
    page.locator("#id_subjective").focus()
    page.keyboard.press("Tab")
    expect(page.locator("#id_objective")).to_be_focused()
    capture(page, root, "keyboard-focus", 320)
    browser = page.context.browser
    assert browser is not None
    # Same browser-zoom metric contract as the existing availability suite:
    # 640 CSS px at DPR 2 is a 1280 physical-pixel window with 200% text.
    native = new_context(
        browser,
        locale="pt-BR",
        java_script_enabled=False,
        storage_state=page.context.storage_state(),
        viewport={"width": 640, "height": 450},
        device_scale_factor=2,
    )
    try:
        fallback = native.new_page()
        goto_settled(fallback, page.url)
        assert fallback.evaluate("devicePixelRatio") == 2
        assert fallback.evaluate("innerWidth") == 640
        fallback.locator("#id_objective").fill("L" * 20000)
        press(fallback, "save")
        reload_settled(fallback)
        expect(fallback.locator("#id_objective")).to_have_value("L" * 20000)
        expect(fallback.locator("[data-revision]")).to_have_attribute(
            "data-revision", "3"
        )
        capture(fallback, root, "native-long-zoom-200", 640)
        target = element_box(fallback.locator('button[value="save"]'))
        assert target["height"] >= 44
    finally:
        native.close()


def reception_denial(
    page: Page, staff: dict[str, str], base: str, root: Path, width: int
) -> None:
    browser = page.context.browser
    assert browser is not None
    denied_context = browser.new_context(
        locale="pt-BR", viewport={"width": width, "height": 900}
    )
    try:
        denied = denied_context.new_page()
        _sign_in_receptionist(denied, base, staff)
        response = goto_settled(denied, page.url)
        assert response is not None
        assert response.status == 403
        assert "Relato sintético salvo" not in denied.content()
        capture(denied, root, "reception-denied", width)
    finally:
        denied_context.close()


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_encounter_journey(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff = availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR", viewport={"width": width, "height": 900}
    )
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    data = seed(staff, DAYS[width])
    base = renewal_base_url
    url = f"{base}/ehr/clinics/{staff['clinic_a']}/encounter/"
    root = renewal_artifact_root
    try:
        _sign_in_physician(page, base, staff)
        goto_settled(page, url)
        expect(page.locator("#encounter-title")).to_be_visible()
        capture(page, root, "empty", width)
        goto_settled(
            page,
            f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{DAYS[width]}/1/",
        )
        expect(page.locator('button[value="open"]')).to_be_visible()
        capture(page, root, "appointment", width)
        # Both authenticated starts use real middleware and the same appointment.
        statuses = page.evaluate(
            """async (url) => {
          const form = document.querySelector('button[value="open"]').form;
          const send = () => {
            const body = new FormData(form); body.set('action','open');
            return fetch(url, {method:'POST', body}).then(r => r.status); };
          return Promise.all([send(), send()]);
        }""",
            url,
        )
        assert statuses == [200, 200]
        press(page, "open")
        capture(page, root, "choose-template", width)
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        version = edit_and_reload(page, staff, root, width)
        failed_save(page, staff, root, width, version)
        goto_settled(page, url)
        expect(page.locator("#id_subjective")).to_have_value("Relato sintético salvo")
        with psycopg.connect(staff["dsn"]) as conn:
            conn.execute(
                "SELECT set_config('app.current_tenant', %s, true)",
                [staff["organization"]],
            )
            assert conn.execute(
                "SELECT count(*) FROM clinic_app.ehr_encounter WHERE appointment_id=%s",
                [data["appointment"]],
            ).fetchone() == (1,)
        if width == 375:
            check_reflow(page, root)
        reception_denial(page, staff, base, root, width)
        assert not errors
        (root / "encounter" / f"report-{width}.json").write_text(
            json.dumps(
                {
                    "width": width,
                    "page_errors": errors,
                    "race_encounters": 1,
                    "save_reload_revision": 2,
                    "stale_http": 409,
                    "failure_http": 503,
                    "reflow": True,
                },
                indent=2,
            )
            + "\n"
        )
    finally:
        context.close()


# ---------------------------------------------------------------------------
# Plan item 27: server autosave, a dropped save, offline retry, two tabs.
# ---------------------------------------------------------------------------

AUTOSAVE = "/api/ui/v1/ehr/autosave/"
AUTOSAVE_DAY = "2035-06-05"
SAVED_TEXT = re.compile(r"Salvo às \d\d:\d\d \(revisão (\d+)\)")
# Every save-state change is recorded in the page (never storage) so the test
# can prove no "saved" state appeared between a dropped save and its replay.
RECORD_STATES_JS = """() => {
  const node = document.getElementById('save-state');
  window.__saveStates = [];
  new MutationObserver(() => window.__saveStates.push(node.dataset.state))
    .observe(node, {attributes: true, childList: true, characterData: true,
                    subtree: true});
}"""


def stored_soap(staff: dict[str, str], version: str) -> tuple[int, dict[str, str]]:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT revision,content FROM clinic_app.ehr_clinicaldocumentversion "
            "WHERE id=%s",
            [version],
        ).fetchone()
        assert row is not None
        plaintext = decrypt(conn, "ehr.clinicaldocumentversion.content", bytes(row[1]))
        assert plaintext is not None
        return row[0], dict(json.loads(plaintext))


def receipts(staff: dict[str, str], command: str) -> int:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT count(*) FROM clinic_app.ehr_draftsavereceipt WHERE command_id=%s",
            [command],
        ).fetchone()
        assert row is not None
        return int(row[0])


def is_autosave(response: Response) -> bool:
    return response.url.endswith(AUTOSAVE) and response.request.method == "POST"


def paused(page: Page) -> None:
    """Hold the page's timers; only ``fast_forward`` fires the debounce."""
    page.clock.pause_at(int(time.time() * 1000) + 1000)


def autosave_after_pause(page: Page) -> Response:
    with page.expect_response(is_autosave) as response:
        page.clock.fast_forward(1500)
    return response.value


@dataclass
class AutosaveScene:
    staff: dict[str, str]
    root: Path
    url: str
    version: str
    page: Page
    bodies: list[object]
    errors: list[str]
    audit: Audit


def saved_revision(status: Locator) -> str:
    match = SAVED_TEXT.fullmatch(status.inner_text().strip())
    assert match is not None
    return match.group(1)


def happy_autosave(scene: AutosaveScene) -> None:
    """Type, pause: only the server's acknowledgement makes the state saved."""
    page, status = scene.page, scene.page.locator("#save-state")
    page.locator("#id_subjective").fill("Relato sintético autosalvo")
    expect(status).to_have_attribute("data-state", "unsaved")
    assert autosave_after_pause(page).status == 200
    expect(status).to_have_attribute("data-state", "saved")
    expect(status).to_have_text(SAVED_TEXT)
    assert saved_revision(status) == "2"
    assert stored_soap(scene.staff, scene.version)[0] == 2
    capture(page, scene.root, "autosave-saved", 1280)


def dropped_then_offline(scene: AutosaveScene) -> list[str]:
    """The save commits, its response is lost, then 30 s offline, then replay."""
    page, status = scene.page, scene.page.locator("#save-state")
    page.evaluate(RECORD_STATES_JS)
    first_retry = len(scene.bodies)
    dropped: list[int] = []

    def drop(route: Route) -> None:
        response = route.fetch()
        dropped.append(response.status)
        route.abort("failed")

    pattern = re.compile(re.escape(AUTOSAVE) + "$")
    page.route(pattern, drop)
    page.locator("#id_subjective").fill("Relato após a queda da rede")
    page.clock.fast_forward(1500)
    # Engine-agnostic: the app's own retry state, reached only after the
    # handler let the server commit and then aborted the response. WebKit
    # emits no "requestfailed" when a request is never intercepted, so that
    # event is not the signal; an unintercepted save ends "saved" and fails
    # here instead of passing silently.
    expect(status).to_have_attribute("data-state", "retrying")
    page.unroute(pattern)
    assert dropped == [200]
    expect(status).to_have_text("Não salvo - tentando novamente")
    revision, content = stored_soap(scene.staff, scene.version)
    assert (revision, content["subjective"]) == (3, "Relato após a queda da rede")
    capture(page, scene.root, "autosave-retrying", 1280)
    page.context.set_offline(offline=True)
    page.clock.fast_forward(30000)
    expect(status).to_have_attribute("data-state", "retrying")
    capture(page, scene.root, "autosave-offline-30s", 1280)
    with page.expect_response(is_autosave) as replay:
        page.context.set_offline(offline=False)
        page.clock.fast_forward(30000)
    assert replay.value.status == 200
    expect(status).to_have_text(SAVED_TEXT)
    assert saved_revision(status) == "3"
    commands = {
        str(body["editor_command_id"])
        for body in scene.bodies[first_retry:]
        if isinstance(body, dict)
    }
    assert len(commands) == 1
    assert receipts(scene.staff, commands.pop()) == 1
    assert stored_soap(scene.staff, scene.version)[0] == 3
    states = [str(state) for state in page.evaluate("window.__saveStates")]
    assert "retrying" in states
    assert "saved" not in states[:-1]
    assert states[-1] == "saved"
    capture(page, scene.root, "autosave-replayed", 1280)
    return states


def second_tab_compares(scene: AutosaveScene) -> Page:
    """A second tab is refused, asks for the lock, then compares and merges."""
    page, status = scene.page, scene.page.locator("#save-state")
    second = page.context.new_page()
    second.on("pageerror", lambda error: scene.errors.append(str(error)))
    second.clock.install()
    goto_settled(second, scene.url)
    expect(second.locator("[data-revision]")).to_have_attribute("data-revision", "3")
    paused(second)
    second_status = second.locator("#save-state")
    second.locator("#id_plan").fill("Plano da segunda aba")
    assert autosave_after_pause(second).status == 423
    expect(second_status).to_have_attribute("data-state", "locked-by-other")
    expect(second.locator("#lock-panel")).to_be_visible()
    capture(second, scene.root, "autosave-locked-by-other", 1280)
    # The lock panel offers the handover request; the page's clock stays paused.
    scene.audit(second, "autosave-locked-by-other", paused_clock=True)
    with second.expect_response(is_autosave) as asked:
        second.locator("[data-request-handover]").click()
    assert (asked.value.status, asked.value.json()["code"]) == (
        423,
        "handover_requested",
    )
    page.locator("#id_assessment").fill("Avaliação da primeira aba")
    handed = autosave_after_pause(page)
    assert (handed.status, handed.json()["lock"]) == (200, "handed_over")
    expect(status).to_have_attribute("data-state", "locked-by-other")
    expect(page.locator("#id_assessment")).to_have_attribute("readonly", "")
    capture(page, scene.root, "autosave-handed-over", 1280)
    scene.audit(page, "autosave-handed-over", paused_clock=True)
    revision, content = stored_soap(scene.staff, scene.version)
    assert revision == 4
    assert content["assessment"] == "Avaliação da primeira aba"
    assert content["plan"] != "Plano da segunda aba"
    compare_and_merge(scene, second, (revision, content))
    return second


def compare_and_merge(
    scene: AutosaveScene, second: Page, stored_before: tuple[int, dict[str, str]]
) -> None:
    """The stale tab's retry opens the scripted compare; the author merges."""
    second_status = second.locator("#save-state")
    with second.expect_response(is_autosave) as retried:
        second.clock.fast_forward(20000)
    assert retried.value.status == 409
    expect(second_status).to_have_attribute("data-state", "conflict")
    expect(second.locator("#conflict-panel")).to_be_visible()
    expect(second.locator("#conflict-plan")).to_be_visible()
    expect(second.locator("#conflict-assessment")).to_be_visible()
    # The saved text is there to be taken back, not for the browser to keep.
    for key in ("plan", "assessment"):
        theirs = second.locator(f'[data-theirs="{key}"]')
        expect(theirs).to_have_attribute("autocomplete", "off")
    assert stored_soap(scene.staff, scene.version) == stored_before
    capture(second, scene.root, "autosave-conflict-compare", 1280)
    # The compare ehr-autosave.js built from the 409, on the same document.
    scene.audit(second, "autosave-conflict-compare", paused_clock=True)
    second.locator('[data-use-saved="assessment"]').click()
    expect(second.locator("#id_assessment")).to_have_value("Avaliação da primeira aba")
    with second.expect_response(is_autosave) as merged:
        second.locator("[data-merge]").click()
    assert (merged.value.status, merged.value.json()["revision"]) == (200, 5)
    expect(second_status).to_have_text(SAVED_TEXT)
    expect(second.locator("#conflict-panel")).to_be_hidden()
    revision, content = stored_soap(scene.staff, scene.version)
    assert revision == 5
    assert content["plan"] == "Plano da segunda aba"
    assert content["assessment"] == "Avaliação da primeira aba"
    capture(second, scene.root, "autosave-merged", 1280)


def test_autosave_survives_a_dropped_save_offline_and_a_second_tab(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    folder = renewal_artifact_root / "encounter"
    folder.mkdir(exist_ok=True, mode=0o700)
    browser = renewal_page.context.browser
    assert browser is not None
    data = seed(staff, AUTOSAVE_DAY)
    # The journey intercepts the autosave request. On WebKit, page.route never
    # sees requests from a page a fetch-handling service worker controls (see
    # engines.py), so this context blocks workers like every intercepting suite.
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        record_video_dir=folder,
        service_workers="block",
    )
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.clock.install()
        _sign_in_physician(page, base, staff)
        goto_settled(
            page,
            f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{AUTOSAVE_DAY}/1/",
        )
        press(page, "open")
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        version = page.locator("[data-version]").get_attribute("data-version")
        assert version is not None
        bodies: list[object] = []
        page.on(
            "request",
            lambda request: (
                bodies.append(request.post_data_json)
                if request.url.endswith(AUTOSAVE)
                else None
            ),
        )
        paused(page)
        scene = AutosaveScene(
            staff,
            renewal_artifact_root,
            page.url,
            version,
            page,
            bodies,
            errors,
            Audit(base, renewal_artifact_root, []),
        )
        happy_autosave(scene)
        states = dropped_then_offline(scene)
        second = second_tab_compares(scene)
        assert not errors
        (folder / "autosave-report.json").write_text(
            json.dumps(
                {
                    "happy_revision": 2,
                    "retry_command_ids": 1,
                    "revision_after_replay": 3,
                    "states_after_drop": states,
                    "locked_http": 423,
                    "conflict_http": 409,
                    "merged_revision": 5,
                    "page_errors": errors,
                    "a11y": scene.audit.results,
                },
                indent=2,
            )
            + "\n"
        )
        first_video, second_video = page.video, second.video
        assert first_video is not None
        assert second_video is not None
    finally:
        context.close()
    first_video.save_as(folder / "autosave.webm")
    second_video.save_as(folder / "autosave-second-tab.webm")
    first_video.delete()
    second_video.delete()


# ---------------------------------------------------------------------------
# Plan item 27: the autosave states, audited with the page's timers running.
# ---------------------------------------------------------------------------

AUDIT_DAY = "2035-06-06"


def audited_saving(page: Page, audit: Audit) -> None:
    """Saving, as in the journey: native submission is held once after the
    product's listener, which cleared every autosave timer."""
    status = page.locator("#save-state")
    page.evaluate("""document.querySelector('#soap-form').addEventListener(
        'submit', event => event.preventDefault(), {once: true})""")
    page.locator("#id_subjective").fill("Relato sintético auditado")
    page.locator('button[value="save"]').click()
    expect(status).to_have_attribute("data-state", "saving")
    audit(page, "saving")
    press(page, "save")
    expect(status).to_have_attribute("data-state", "saved")


def audited_retrying(page: Page, audit: Audit) -> None:
    """Retrying: the first autosave fails and every retry is held unanswered.

    A retry sets no other state, so retrying holds still while the page's
    timers run; the held retries end with the context.
    """
    status = page.locator("#save-state")
    failed: list[int] = []
    held: list[Route] = []

    def fail_then_hold(route: Route) -> None:
        if failed:
            held.append(route)
            return
        failed.append(503)
        route.fulfill(status=503, content_type="application/json", body="{}")

    page.route(f"**{AUTOSAVE}", fail_then_hold)
    with page.expect_response(is_autosave) as first:
        page.locator("#id_plan").fill("Plano sintético em nova tentativa")
    assert first.value.status == 503
    expect(status).to_have_attribute("data-state", "retrying")
    audit(page, "autosave-retrying")
    expect(status).to_have_attribute("data-state", "retrying")


def audited_conflict(stale: Page, audit: Audit) -> None:
    """Conflict: the stale tab's native save opens the compare."""
    stale.locator("#id_subjective").fill("Edição antiga não salva")
    with stale.expect_response(lambda r: r.request.method == "POST") as saved:
        press(stale, "save")
    assert saved.value.status == 409
    expect(stale.locator("#save-state")).to_have_attribute("data-state", "conflict")
    expect(stale.locator("#conflict-panel")).to_be_visible()
    audit(stale, "conflict")


def test_autosave_saving_retrying_and_conflict_pass_axe_and_target_checks(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    base = renewal_base_url
    root = renewal_artifact_root
    data = seed(staff, AUDIT_DAY)
    audit = Audit(base, root, [])
    browser = renewal_page.context.browser
    assert browser is not None
    # The retrying state intercepts the autosave, and check_page observes
    # axe-core's response: workers are blocked as in the scene above.
    context = browser.new_context(
        locale="pt-BR", viewport={"width": 1280, "height": 900}, service_workers="block"
    )
    errors: list[str] = []
    try:
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        _sign_in_physician(page, base, staff)
        goto_settled(
            page,
            f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{AUDIT_DAY}/1/",
        )
        press(page, "open")
        page.locator("#template-id").select_option(data["specialty"])
        press(page, "template")
        stale = context.new_page()
        stale.on("pageerror", lambda error: errors.append(str(error)))
        goto_settled(stale, page.url)
        audited_saving(page, audit)
        audited_retrying(page, audit)
        audited_conflict(stale, audit)
        assert not errors
        folder = root / "encounter"
        folder.mkdir(exist_ok=True, mode=0o700)
        (folder / "a11y-autosave-states.json").write_text(
            json.dumps({"page_errors": errors, "a11y": audit.results}, indent=2) + "\n"
        )
    finally:
        context.close()


# ---------------------------------------------------------------------------
# Plan item 27: the unscheduled start and the episode panel, audited.
# ---------------------------------------------------------------------------


def registered_physician(staff: dict[str, str]) -> dict[str, str]:
    """A clinic A physician with a current synthetic registration.

    ``encounter.open_unscheduled`` and the episode panel's ``clinical.read``
    need one. The shared fixture's physicians have none, and changing theirs
    would leak into other scenes, so this scene seeds its own physician.
    """
    user = str(uuid4())
    username = f"dra-registrada-{secrets.token_hex(2)}"
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.identity_user "
            "(id, username, password, email, first_name, last_name, is_active, "
            "is_staff, is_superuser, date_joined) "
            "VALUES (%s, %s, %s, %s, '', '', true, false, false, now())",
            [
                user,
                username,
                make_password(staff["password"]),
                f"{username}@encounter.invalid",
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.identity_userclinicrole "
            "(id, user_id, organization_id, clinic_id, role, "
            "workflow_bundle_version) VALUES (%s, %s, %s, %s, 'physician', 1)",
            [str(uuid4()), user, staff["organization"], staff["clinic_a"]],
        )
        registered = conn.execute(
            "INSERT INTO clinic_app.identity_professionalregistration "
            "(id, organization_id, clinic_id, user_id, role, council, number, "
            "jurisdiction, synthetic, status, valid_from, valid_to) "
            "SELECT %s, %s, c.id, %s, 'physician', 'CRM', %s, c.crm_uf, true, "
            "'regular', now() - interval '1 day', now() + interval '1 day' "
            "FROM clinic_app.identity_clinic c WHERE c.id = %s",
            [
                str(uuid4()),
                staff["organization"],
                user,
                encrypt(conn, "identity.registration.number", b"SINTETICO-0027"),
                staff["clinic_a"],
            ],
        )
        assert registered.rowcount == 1
        seed_totp_device(conn, user, new_totp_key())
    return {**staff, "physician_a": username, "physician_a_id": user}


def first_physician_episode(
    page: Page, root: Path, audit: Audit, enrollment: str
) -> None:
    """The unscheduled start, a refused episode title and an opened episode."""
    expect(page.locator("#unscheduled-panel")).to_be_visible()
    capture(page, root, "unscheduled-start", 1280)
    audit(page, "unscheduled-start")
    page.locator("#unscheduled-patient").select_option(enrollment)
    page.locator('input[name="reason"][value="phone_follow_up"]').check()
    press(page, "open_unscheduled")
    expect(page.locator('[data-unscheduled-reason="phone_follow_up"]')).to_be_visible()
    expect(page.locator("#episode-new-title")).to_be_visible()
    capture(page, root, "unscheduled-encounter", 1280)
    audit(page, "unscheduled-encounter")
    # Spaces pass the native required check; the server refuses them.
    page.locator("#episode-new-title").fill("   ")
    press(page, "episode_open")
    expect(page.locator("#episode-panel [role=alert]")).to_be_visible()
    capture(page, root, "episode-error", 1280)
    audit(page, "episode-error")
    page.locator("#episode-new-title").fill("Episódio sintético")
    press(page, "episode_open")
    expect(page.locator('[data-episode-state="open"]')).to_be_visible()
    capture(page, root, "episode-open", 1280)
    audit(page, "episode-open")


def second_physician_links(
    page: Page, root: Path, audit: Audit, enrollment: str
) -> None:
    """Another physician's unlinked visit joins the open episode, then closes it."""
    expect(page.locator("#unscheduled-panel")).to_be_visible()
    page.locator("#unscheduled-patient").select_option(enrollment)
    press(page, "open_unscheduled")
    # The patient's open episode is offered beside a new one.
    expect(page.locator("#episode-id")).to_be_visible()
    expect(page.locator('button[value="episode_link"]')).to_be_visible()
    capture(page, root, "episode-select", 1280)
    audit(page, "episode-select")
    press(page, "episode_link")
    expect(page.locator('[data-episode-state="open"]')).to_be_visible()
    capture(page, root, "episode-linked", 1280)
    audit(page, "episode-linked")
    press(page, "episode_close")
    expect(page.locator('[data-episode-state="closed"]')).to_be_visible()
    capture(page, root, "episode-closed", 1280)
    # A closed episode on a visit without a draft offers no owned control.
    audit(page, "episode-closed", controls=False)


def test_unscheduled_start_and_episode_states_pass_axe_and_target_checks(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    first = registered_physician(availability_staff)
    second = registered_physician(availability_staff)
    data = seed_patient(first)
    base = renewal_base_url
    root = renewal_artifact_root
    audit = Audit(base, root, [])
    browser = renewal_page.context.browser
    assert browser is not None
    # check_page observes axe-core's response; workers are blocked as in the
    # autosave scenes (engines.py: WebKit hides a controlled page's requests).
    contexts = [
        browser.new_context(
            locale="pt-BR",
            viewport={"width": 1280, "height": 900},
            service_workers="block",
        )
        for _ in range(2)
    ]
    errors: list[str] = []
    try:
        scenes = (
            (first, first_physician_episode),
            (second, second_physician_links),
        )
        for context, (physician, scene) in zip(contexts, scenes, strict=True):
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            _sign_in_physician(page, base, physician)
            goto_settled(page, f"{base}/ehr/clinics/{first['clinic_a']}/encounter/")
            scene(page, root, audit, data["enrollment"])
        assert not errors
        (root / "encounter" / "a11y-unscheduled-episodes.json").write_text(
            json.dumps({"page_errors": errors, "a11y": audit.results}, indent=2) + "\n"
        )
    finally:
        for context in contexts:
            context.close()


# ---------------------------------------------------------------------------
# Every note has the same address, so Back brings the note that was opened last.
# ---------------------------------------------------------------------------

FIRST_NOTE = {field: f"Primeira nota: {field}" for field in FIELDS}
SECOND_NOTE = {field: f"Segunda nota: {field}" for field in FIELDS}
ONLY_TYPED = "Plano digitado e não salvo"


@contextmanager
def note_window(browser: Browser, signed_in: Page, *, script: bool) -> Iterator[Page]:
    """A window of the same session, where the test can also stop the saves."""
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        java_script_enabled=script,
        service_workers="block",
        storage_state=signed_in.context.storage_state(),
    )
    try:
        yield context.new_page()
    finally:
        context.close()


def open_visit(page: Page, base: str, staff: dict[str, str], day: str) -> None:
    goto_settled(
        page, f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{day}/1/"
    )
    press(page, "open")


def new_note(
    page: Page, base: str, staff: dict[str, str], day: str, words: dict[str, str]
) -> str:
    data = seed(staff, day)
    open_visit(page, base, staff, day)
    page.locator("#template-id").select_option(data["specialty"])
    press(page, "template")
    version = page.locator("[data-version]").get_attribute("data-version")
    assert version is not None
    save_words(page, words)
    return version


def save_words(page: Page, words: dict[str, str]) -> None:
    for field, text in words.items():
        page.locator(f"#id_{field}").fill(text)
    press(page, "save")


def note_page(*, kept: bool) -> Callable[[Route], None]:
    """Serve the note as it is, or (``kept``) as it was when a browser kept its text.

    Both go through the same interception, so only the attributes differ.
    """

    def answer(route: Route) -> None:
        if route.request.method != "GET":
            route.continue_()
            return
        page = route.fetch()
        body = page.text()
        assert 'autocomplete="off"' in body
        if kept:
            body = body.replace(' autocomplete="off"', "")
        route.fulfill(response=page, body=body)

    return answer


# Firefox puts the words it kept of a closed tab back with an input event of its own
# that names no kind of edit. WebKit sends dictated words with the same one. A script
# cannot send a trusted event, so here the page's listeners are told that this one is.
UNNAMED_EDITS_ARE_TRUSTED_JS = """(() => {
  const add = EventTarget.prototype.addEventListener;
  const trusted = (event) => new Proxy(event, {get: (target, name) => {
    if (name === "isTrusted") return true;
    const value = target[name];
    return typeof value === "function" ? value.bind(target) : value;
  }});
  EventTarget.prototype.addEventListener = function (type, listener, options) {
    const heard = type !== "input" ? listener : function (event) {
      listener.call(this, event.inputType === "" ? trusted(event) : event);
    };
    add.call(this, type, heard, options);
  };
})()"""
UNNAMED_EDIT_JS = """(field, words) => {
  field.value = words;
  field.dispatchEvent(new InputEvent("input", {bubbles: true}));
}"""


def refuse_saves(page: Page) -> list[str]:
    """Let no autosave reach the server; return the ones the page tries."""
    tried: list[str] = []

    def refuse(route: Route) -> None:
        tried.append(route.request.url)
        route.abort()

    page.route(f"**{AUTOSAVE}", refuse)
    return tried


def shown(page: Page) -> dict[str, str]:
    return {field: page.locator(f"#id_{field}").input_value() for field in FIELDS}


@pytest.mark.parametrize("script", [True, False], ids=["scripted", "native"])
def test_back_never_shows_or_saves_the_words_of_another_note(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    script: bool,
) -> None:
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    days = (f"2035-07-{10 + script}", f"2035-07-{12 + script}")
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        first = new_note(signed_in, base, staff, days[0], FIRST_NOTE)
        note = signed_in.url
        second = new_note(signed_in, base, staff, days[1], SECOND_NOTE)
        for kept in (True, False):
            with note_window(browser, signed_in, script=script) as page:
                page.route("**/ehr/clinics/*/encounter/", note_page(kept=kept))
                open_visit(signed_in, base, staff, days[0])
                goto_settled(page, note)
                expect(page.locator("[data-version]")).to_have_attribute(
                    "data-version", first
                )
                saves = refuse_saves(page)
                page.locator("#id_plan").fill(ONLY_TYPED)
                click_to_navigate(
                    page.get_by_role("link", name="Voltar à agenda", exact=True)
                )
                open_visit(signed_in, base, staff, days[1])
                saves.clear()
                if script:
                    page.clock.install()
                go_back_settled(page)
                expect(page.locator("[data-version]")).to_have_attribute(
                    "data-version", second
                )
                if kept:
                    # What the attributes prevent: the first note's words in the second.
                    assert shown(page) == {**SECOND_NOTE, "plan": ONLY_TYPED}
                    continue
                assert shown(page) == SECOND_NOTE
                state = page.locator("#save-state")
                expect(state).to_have_attribute("data-state", "saved")
                if script:
                    page.clock.run_for(5_000)
                assert saves == []
                own = {**SECOND_NOTE, "plan": "Segunda nota, completa"}
                save_words(page, own)
                press_in_view(page, "finalize")
                expect(page.locator("[data-version]")).to_have_attribute(
                    "data-state", "finalized"
                )
        assert stored_soap(staff, first) == (2, FIRST_NOTE)
        assert stored_soap(staff, second) == (3, own)
    finally:
        signed_in.context.close()


def test_back_shows_the_newest_text_of_the_same_note(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        version = new_note(signed_in, base, staff, "2035-07-14", FIRST_NOTE)
        with note_window(browser, signed_in, script=True) as page:
            goto_settled(page, signed_in.url)
            saves = refuse_saves(page)
            page.locator("#id_plan").fill(ONLY_TYPED)
            click_to_navigate(
                page.get_by_role("link", name="Voltar à agenda", exact=True)
            )
            newest = {**FIRST_NOTE, "plan": "Plano salvo em outra aba"}
            save_words(signed_in, newest)
            saves.clear()
            page.clock.install()
            go_back_settled(page)
            assert shown(page) == newest
            expect(page.locator("#save-state")).to_have_attribute("data-state", "saved")
            page.clock.run_for(5_000)
            assert saves == []
        assert stored_soap(staff, version) == (3, newest)
    finally:
        signed_in.context.close()


def test_words_typed_before_the_script_ran_are_saved(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        version = new_note(signed_in, base, staff, "2035-07-15", FIRST_NOTE)
        with note_window(browser, signed_in, script=True) as page:
            held: list[Route] = []
            script = "**/js/ehr-autosave.js*"
            page.route(script, lambda route: held.extend([route]))
            with page.expect_request(script):
                goto_settled(page, signed_in.url, wait_until="commit")
            page.locator("#id_plan").fill(ONLY_TYPED)
            state = page.locator("#save-state")
            expect(state).to_have_attribute("data-state", "saved")
            held[0].continue_()
            expect(state).to_have_text(SAVED_TEXT)
        saved = {**FIRST_NOTE, "plan": ONLY_TYPED}
        assert stored_soap(staff, version) == (3, saved)
    finally:
        signed_in.context.close()


def test_only_firefox_undoes_an_edit_that_names_no_kind(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    """In Firefox these are words of a closed tab; elsewhere a person dictated them."""
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        version = new_note(signed_in, base, staff, "2035-07-16", FIRST_NOTE)
        with note_window(browser, signed_in, script=True) as page:
            page.add_init_script(UNNAMED_EDITS_ARE_TRUSTED_JS)
            goto_settled(page, signed_in.url)
            plan, state = page.locator("#id_plan"), page.locator("#save-state")
            plan.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
            words = ONLY_TYPED
            if browser.browser_type.name == "firefox":
                assert shown(page) == FIRST_NOTE
                expect(state).to_have_attribute("data-state", "saved")
                words = "Plano que a pessoa digitou"
                plan.fill(words)
                plan.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
            assert shown(page) == {**FIRST_NOTE, "plan": words}
            expect(state).to_have_text(SAVED_TEXT)
            assert stored_soap(staff, version) == (3, {**FIRST_NOTE, "plan": words})
            # A comparison holds the saved text, and that text can come back too.
            goto_settled(signed_in, signed_in.url)
            save_words(signed_in, {"plan": "Plano salvo em outra aba"})
            plan.fill("Plano desta aba")
            expect(state).to_have_attribute("data-state", "conflict")
            theirs = page.locator('[data-theirs="plan"]')
            theirs.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
            undone = browser.browser_type.name == "firefox"
            saved = "Plano salvo em outra aba" if undone else ONLY_TYPED
            assert theirs.input_value() == saved
    finally:
        signed_in.context.close()


def test_the_saved_text_someone_chose_is_what_is_stored(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    """On a slow page, words of a closed tab can come back after the choice."""
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        # The section starts empty: what is lost here is lost without a trace.
        words = {**FIRST_NOTE, "subjective": ""}
        version = new_note(signed_in, base, staff, "2035-07-17", words)
        with note_window(browser, signed_in, script=True) as page:
            page.add_init_script(UNNAMED_EDITS_ARE_TRUSTED_JS)
            goto_settled(page, signed_in.url)
            chosen = "Relato salvo em outra aba"
            save_words(signed_in, {"subjective": chosen})
            page.locator("#id_plan").fill("Plano desta aba")
            state = page.locator("#save-state")
            expect(state).to_have_attribute("data-state", "conflict")
            page.locator('[data-use-saved="subjective"]').click()
            subjective = page.locator("#id_subjective")
            expect(subjective).to_have_value(chosen)
            subjective.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
            undone = browser.browser_type.name == "firefox"
            page.locator("[data-merge]").click()
            expect(state).to_have_text(SAVED_TEXT)
        saved = {"subjective": chosen if undone else ONLY_TYPED}
        assert stored_soap(staff, version) == (
            4,
            {**FIRST_NOTE, "plan": "Plano desta aba", **saved},
        )
    finally:
        signed_in.context.close()


def test_the_guard_covers_every_field_for_text(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    base, staff = renewal_base_url, registered_physician(availability_staff)
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        new_note(signed_in, base, staff, "2035-07-18", FIRST_NOTE)
        with note_window(browser, signed_in, script=True) as page:
            refuse_saves(page)
            page.add_init_script(UNNAMED_EDITS_ARE_TRUSTED_JS)
            goto_settled(page, signed_in.url)
            undone = browser.browser_type.name == "firefox"
            covered = page.locator('main [autocomplete="off"]:not(form):visible')
            fields = covered.and_(page.locator(":not(select)"))
            lists = covered.and_(page.locator("select:enabled"))
            names = {field.get_attribute("name") for field in fields.all()}
            assert names >= {*FIELDS, "title"}
            # A choice in a list never names the kind of edit, so the guard cannot
            # judge it: it has to leave what a person chooses.
            assert "kind" in {field.get_attribute("name") for field in lists.all()}
            for field in lists.all():
                before = field.evaluate("field => field.selectedIndex")
                field.press("ArrowDown")
                # A list that the guard empties is at -1.
                assert field.evaluate("field => field.selectedIndex") == before + 1
            for field in fields.all():
                own = field.input_value()
                field.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
                expect(field).to_have_value(own if undone else ONLY_TYPED)
                field.fill("Digitado nesta página")
                field.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
                kept = "Digitado nesta página" if undone else ONLY_TYPED
                expect(field).to_have_value(kept)
    finally:
        signed_in.context.close()
