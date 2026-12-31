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
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import psycopg
import pytest
from django.contrib.auth.hashers import make_password
from django.utils.translation import gettext as _
from ops.testing.process_helpers import run_process
from playwright.sync_api import expect
from psycopg.types.json import Jsonb

from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import lock_dsn, new_totp_key
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    go_back_settled,
    go_forward_settled,
    goto_settled,
    reload_settled,
)
from renewal.browser._page_wait import evaluate_js, wait_for_js
from renewal.browser._protected import decrypt, encrypt
from renewal.browser._totp_devices import seed_totp_device
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import (
    element_box,
    full_page_screenshot,
    new_context,
    tap_by_page_clock,
)
from renewal.browser.support_managers import seed_ai_admin
from renewal.browser.test_availability import (
    _sign_in_physician,
    _sign_in_receptionist,
    availability_staff,
)
from renewal.browser.test_patient_access import SETTLED_JS
from renewal.browser.test_questionnaires import _seed as seed_patient

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from playwright.sync_api import (
        Browser,
        BrowserContext,
        Dialog,
        FloatRect,
        Locator,
        Page,
        Request,
        Response,
        Route,
        ViewportSize,
    )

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


def open_agenda_encounter(page: Page) -> None:
    # Both readiness and denial dispatch an agenda poll. Wait for its HTMX
    # replacement before a pointer click can span two different opening buttons.
    expect(page.locator("#agenda-shell")).to_have_attribute(
        "data-realtime-state", re.compile(r"^(connected|offline|denied)$")
    )
    wait_for_js(page, SETTLED_JS)
    click_to_navigate(page.locator('button[value="open"]'))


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
            # A visit without an appointment, and still without a draft.
            expect_tools(
                page,
                without=(
                    "Synthetic prescription",
                    "Issue a document",
                    "Review source-linked AI suggestions",
                    "Teleconsultation",
                ),
            )
        assert not errors
        (root / "encounter" / "a11y-unscheduled-episodes.json").write_text(
            json.dumps({"page_errors": errors, "a11y": audit.results}, indent=2) + "\n"
        )
    finally:
        for context in contexts:
            context.close()


# ---------------------------------------------------------------------------
# The page opens on the note, its tools stand beside it, and nothing is lost.
# ---------------------------------------------------------------------------

MAX_TITLE_TOP_PX = 112
MIN_LINES = 5
DESKS: tuple[ViewportSize, ...] = (
    {"width": 1440, "height": 900},
    {"width": 1280, "height": 900},
    {"width": 1024, "height": 768},
)
# From a desk to a phone, one with its keyboard open.
TYPING: dict[str, ViewportSize] = {
    "desk": {"width": 1280, "height": 900},
    "small-desk": {"width": 1024, "height": 640},
    "tablet": {"width": 768, "height": 1024},
    "phone": {"width": 390, "height": 844},
    "phone-keyboard": {"width": 390, "height": 480},
}
SOAP = {field: f"Registro sintético: {field}" for field in FIELDS}
HELD = "Salve o rascunho antes de finalizar: a finalização usa somente a revisão salva."
BACK, KEEP = "Voltar à nota", "Manter este paciente"
LEAVE = "Leave this patient and lose unsaved changes?"
LOST = "As alterações desta página que ainda não foram salvas serão perdidas. "
SAVE_IN_NOTE = f"{LOST}Volte à nota para salvá-las."
KEEP_PATIENT = f"{LOST}Mantenha este paciente para voltar e salvá-las."
# Every tool of a scheduled visit with a draft, and where it leads.
TOOLS = {
    "Synthetic prescription": r"/prescription/clinics/[^/]+/draft/$",
    "Issue a document": r"/prescription/clinics/[^/]+/clinical-documents/$",
    "Attachments": r"/ehr/clinics/[^/]+/attachments/$",
    "Problems and allergies": r"/ehr/clinics/[^/]+/history/$",
    "Review transcript": r"/clinics/[^/]+/scribe/transcript/$",
    "Review source-linked AI suggestions": r"/clinics/[^/]+/scribe/review/$",
    "Teleconsultation": r"/teleconsult/clinics/[^/]+/$",
}
FINAL_ACTIONS = '#finalize-form button:is([value="finalize"], [value="discard"])'
BOX_JS = """(element) => {
  const {left, top, right, bottom} = element.getBoundingClientRect();
  return {left, top, right, bottom};
}"""
# The field in use: its lines, and each corner of it that something else covers.
IN_USE_JS = """() => {
  const field = document.activeElement;
  const {left, top, right, bottom} = field.getBoundingClientRect();
  const {fontSize, lineHeight, paddingTop, paddingBottom} = getComputedStyle(field);
  const line = parseFloat(lineHeight) || 1.2 * parseFloat(fontSize);
  const inner = field.clientHeight - parseFloat(paddingTop) - parseFloat(paddingBottom);
  const corners = [[left + 3, top + 3], [right - 3, top + 3], [left + 3, bottom - 3]];
  return {id: field.id, lines: inner / line, covered: corners.filter(
    ([x, y]) => document.elementFromPoint(x, y) !== field)};
}"""
# The line someone types on, once the page has settled: what covers it, or the state.
TYPED_LINE_JS = """() => new Promise((done) => {
  const measure = () => {
    const field = document.activeElement;
    const status = document.getElementById('save-state');
    const style = getComputedStyle(field);
    const zoom = parseFloat(document.documentElement.style.zoom) || 1;
    const {left, top} = field.getBoundingClientRect();
    const row = field.value.slice(0, field.selectionStart).split('\\n').length - 1;
    const height = parseFloat(style.lineHeight);
    const start = top + (parseFloat(style.borderTopWidth) - field.scrollTop
      + parseFloat(style.paddingTop) + row * height) * zoom;
    const at = (x, y) => document.elementFromPoint(x, y);
    const name = (hit) => hit ? hit.id || hit.className || hit.tagName : 'the edge';
    const line = [0.15, 0.5, 0.85].map((part) =>
      at(left + 20 * zoom, start + part * height * zoom)
    ).filter((hit) => hit !== field);
    const box = status.getBoundingClientRect();
    const state = [[box.left + 3, box.top + 3], [box.right - 3, box.bottom - 3]].map(
      ([x, y]) => at(x, y)).filter((hit) => !status.contains(hit));
    done({line: line.map(name), state: state.map(name)});
  };
  let frames = 3;
  const next = () => frames-- ? requestAnimationFrame(next) : measure();
  next();
})"""
# Whether a control is painted and nothing covers its middle.
ON_TOP_JS = """(control) => {
  const {left, right, top, bottom} = control.getBoundingClientRect();
  return control.checkVisibility({opacityProperty: true, visibilityProperty: true})
    && document.elementFromPoint((left + right) / 2, (top + bottom) / 2) === control;
}"""
# Where a link or the button of a form leads. A field named action hides form.action.
LEADS_JS = """(tool) => tool.form ? tool.form.getAttribute('action') : tool.href"""
# At every change of the save state, how far down the page the field in use stands.
RECORD_PLACE_JS = """() => {
  const status = document.getElementById('save-state');
  const place = () => window.__places.push([status.dataset.state,
    Math.round(document.activeElement.getBoundingClientRect().top + scrollY)]);
  window.__places = [];
  place();
  new MutationObserver(place).observe(status, {attributes: true, childList: true});
}"""


@pytest.fixture
def note_context(renewal_page: Page) -> Iterator[BrowserContext]:
    """One signed-out context for each scene, closed also when the scene fails."""
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR", viewport=TYPING["desk"], service_workers="block"
    )
    yield context
    context.close()


def visit_state(staff: dict[str, str], page: Page) -> str:
    """What the database says about the visit on the page."""
    encounter = page.locator("[data-encounter]").get_attribute("data-encounter")
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT state FROM clinic_app.ehr_encounter WHERE id=%s", [encounter]
        ).fetchone()
    assert row is not None
    return str(row[0])


def open_draft(page: Page, base: str, staff: dict[str, str], day: str) -> str:
    """Sign in, start an arrived visit and create its draft; return the version."""
    data = seed(staff, day)
    _sign_in_physician(page, base, staff)
    goto_settled(
        page, f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{day}/1/"
    )
    open_agenda_encounter(page)
    page.locator("#template-id").select_option(data["specialty"])
    press(page, "template")
    version = page.locator("[data-version]").get_attribute("data-version")
    assert version is not None
    goto_settled(page, page.url)
    return version


def boxes(page: Page, *selectors: str) -> list[dict[str, float]]:
    return [page.locator(selector).evaluate(BOX_JS) for selector in selectors]


def expect_tools(page: Page, *, without: tuple[str, ...] = ()) -> None:
    """Each tool that applies is in sight and leads where its name says."""
    region = page.get_by_role("region", name=_("Note tools"))
    controls = region.locator("li").locator('button, a[href]:not([href^="#"])')
    offered = {control.inner_text().strip() for control in controls.all()}
    assert offered == {_(name) for name in TOOLS if name not in without}
    for name, target in TOOLS.items():
        role: Literal["link", "button"] = (
            "link" if name == "Teleconsultation" else "button"
        )
        tool = region.get_by_role(role, name=_(name), exact=True)
        if name in without:
            expect(tool).to_have_count(0)
            continue
        tool.scroll_into_view_if_needed()
        assert_seen(tool)
        leads = tool.evaluate(LEADS_JS)
        assert re.search(target, leads), (name, leads)
    kind = region.get_by_label(_("Clinical document kind"))
    chip = region.locator("summary", has_text=_("Simulation"))
    if "Issue a document" in without:
        expect(kind).to_have_count(0)
        expect(chip).to_have_count(0)
        return
    kind.scroll_into_view_if_needed()
    expect(kind).to_be_in_viewport(ratio=1)
    assert kind.evaluate(ON_TOP_JS)
    chip.scroll_into_view_if_needed()
    assert_seen(chip)


def test_the_page_opens_on_the_note_with_its_tools_beside_it(
    note_context: BrowserContext,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page, base = note_context.new_page(), renewal_base_url
    open_draft(page, base, availability_staff, "2035-06-10")
    expect(page.locator("[data-work-start] #id_subjective")).to_have_count(1)
    assert_work_starts(page)
    assert_reflows(page)
    tools = page.get_by_role("region", name=_("Note tools"))
    for size in DESKS:
        page.set_viewport_size(size)
        width = size["width"]
        title = page.locator("#encounter-title").evaluate(BOX_JS)
        assert title["top"] <= MAX_TITLE_TOP_PX, (width, title)
        note, beside = page.locator("#id_subjective"), tools.evaluate(BOX_JS)
        box = note.evaluate(BOX_JS)
        if width >= 1280:
            assert beside["left"] >= box["right"], (width, beside, box)
            # On the first screen, before anything scrolls.
            assert_seen(tools.get_by_role("button", name=_("Synthetic prescription")))
        else:
            last = page.locator("#finalize-form").evaluate(BOX_JS)
            assert beside["top"] >= last["bottom"], (width, beside, last)
        expect_tools(page)
        page.evaluate("() => scrollTo(0, 0)")
    capture(page, renewal_artifact_root, "note-first", 1024)
    # What finishes a note stands apart: after its notice, and never a slip away.
    page.set_viewport_size(TYPING["phone"])
    save, notice, final, discard = boxes(
        page,
        'button[value="save"]',
        "#finalize-form p",
        'button[value="finalize"]',
        'button[value="discard"]',
    )
    assert final["top"] >= notice["bottom"] >= save["bottom"]
    assert final["top"] - save["bottom"] >= 2 * MIN_TARGET_PX
    assert discard["top"] - final["bottom"] >= MIN_TARGET_PX / 2
    Audit(base, renewal_artifact_root, [])(page, "note-first")
    # With large text the state takes a line of its own, and the fields stay in reach.
    page.set_viewport_size(TYPING["phone"])
    page.evaluate("() => { document.documentElement.style.fontSize = '200%'; }")
    page.locator("#id_subjective").scroll_into_view_if_needed()
    field, row = boxes(page, "#id_subjective", ".ehr-bar")
    assert field["bottom"] <= row["top"], (field, row)
    assert_seen(page.locator("#save-state"))


@pytest.mark.parametrize("window", TYPING)
def test_the_save_state_stays_in_sight_and_nothing_moves_while_someone_types(
    note_context: BrowserContext,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    window: str,
) -> None:
    page, staff = note_context.new_page(), availability_staff
    day = f"2035-06-{11 + list(TYPING).index(window)}"
    version = open_draft(page, renewal_base_url, staff, day)
    page.set_viewport_size(TYPING[window])
    status = page.locator("#save-state")
    page.locator("#id_subjective").focus()
    for revision, field in enumerate(FIELDS, start=2):
        expect(page.locator(f"#id_{field}")).to_be_focused()
        page.evaluate(RECORD_PLACE_JS)
        with page.expect_response(is_autosave):
            page.keyboard.type(SOAP[field])
            expect(status).to_have_attribute("data-state", "unsaved")
            assert_seen(status)
        expect(status).to_have_text(re.compile(rf"revisão {revision}\)"))
        assert_seen(status)
        in_use = evaluate_js(page, IN_USE_JS)
        assert in_use["id"] == f"id_{field}"
        assert in_use["lines"] >= MIN_LINES, in_use
        assert not in_use["covered"], (window, in_use)
        places = page.evaluate("window.__places")
        assert {"unsaved", "saving", "saved"} <= {state for state, _top in places}
        assert len({top for _state, top in places}) == 1, (window, field, places)
        page.keyboard.press("Tab")
    assert stored_soap(staff, version) == (5, SOAP)
    capture(page, renewal_artifact_root, f"typing-{window}", TYPING[window]["width"])


def test_words_typed_during_a_save_are_asked_about_and_kept(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """The answer to a save is about the words that were sent, not about later ones."""
    page = note_context.new_page()
    version = open_draft(page, renewal_base_url, availability_staff, "2035-06-16")
    note_url, plan = page.url, page.locator("#id_plan")
    page.clock.install()
    paused(page)
    held = hold(page, f"**{AUTOSAVE}")
    with page.expect_request(f"**{AUTOSAVE}"):
        plan.fill("Última frase")
        page.clock.fast_forward(1500)
    plan.press("End")
    page.keyboard.type(" ditada")
    with page.expect_response(is_autosave):
        held[0].continue_()
    expect(page.locator("[data-saved-revision]")).to_have_text("2")
    assert stored_soap(availability_staff, version)[1]["plan"] == "Última frase"
    # A link: the browser asks. A tool: the page does. Staying keeps every word.
    page.once("dialog", lambda question: question.dismiss())
    with page.expect_event("dialog") as asked:
        page.get_by_role("link", name="Voltar à agenda", exact=True).click()
    assert asked.value.type == "beforeunload"
    tool = page.get_by_role("button", name=_("Synthetic prescription"))
    tool.click()
    dialog = page.locator("#context-switch-dialog")
    expect(dialog).to_be_visible()
    dialog.locator("[data-context-keep]").click()
    assert page.url == note_url
    expect(plan).to_have_value("Última frase ditada")
    page.unroute(f"**{AUTOSAVE}")
    autosave_after_pause(page)
    expect(page.locator("#save-state")).to_have_text(SAVED_TEXT)
    click_to_navigate(tool)
    assert page.url != note_url
    assert stored_soap(availability_staff, version)[1]["plan"] == "Última frase ditada"


LOCKED = 423
NOT_SAVED = {"retrying": 20, "error": 21, "locked-by-other": 22, "conflict": 23}
ONLY_HERE = "Plano que só está nesta aba"


def drop_saves(page: Page, state: str) -> None:
    """Let the server take no save, and bring the note into ``state``."""
    line = {"kind": "removed", "text": "Outro plano"}
    section = {"section": "plan", "theirs": "Outro plano", "lines": [line]}
    answers: dict[str, tuple[int, dict[str, object]]] = {
        "error": (403, {"code": "denied"}),
        "locked-by-other": (423, {"code": "locked"}),
        "conflict": (409, {"current_revision": 2, "diff": [section]}),
    }

    def answer(route: Route) -> None:
        if state not in answers:
            route.abort()
            return
        status, body = answers[state]
        route.fulfill(status=status, json=body)

    page.route("**/ehr/autosave/", answer)
    page.locator("#id_plan").fill(ONLY_HERE)
    expect(page.locator("#save-state")).to_have_attribute("data-state", state)


@pytest.mark.parametrize("state", NOT_SAVED)
def test_no_way_out_drops_text_that_the_server_does_not_have(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    state: str,
) -> None:
    page = note_context.new_page()
    day = f"2035-06-{NOT_SAVED[state]}"
    open_draft(page, renewal_base_url, availability_staff, day)
    url, plan = page.url, page.locator("#id_plan")
    drop_saves(page, state)
    ways_out = page.locator("form[data-context-switch] button[type=submit]:visible")
    # The tools that are forms, "Fechar paciente" and, where offered, the record.
    forms = {_(name) for name in TOOLS if name != "Teleconsultation"}
    offered = {way_out.inner_text().strip() for way_out in ways_out.all()}
    assert offered - {_("Open longitudinal record")} == {*forms, _("Close patient")}
    dialog = page.locator("#context-switch-dialog")
    for way_out in ways_out.all():
        way_out.click()
        expect(dialog).to_be_visible()
        dialog.locator("[data-context-keep]").click()
        expect(dialog).to_be_hidden()
        assert page.url == url
        expect(plan).to_have_value(ONLY_HERE)


@pytest.mark.parametrize("state", NOT_SAVED)
def test_the_browser_asks_before_a_link_a_reload_or_closing_the_tab(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    state: str,
) -> None:
    page = note_context.new_page()
    day = f"2035-08-{NOT_SAVED[state]}"
    version = open_draft(page, renewal_base_url, availability_staff, day)
    url, plan = page.url, page.locator("#id_plan")
    drop_saves(page, state)

    def dismiss(question: Dialog) -> None:
        question.dismiss()

    page.on("dialog", dismiss)

    def stays(leave: Callable[[], object]) -> None:
        with page.expect_event("dialog", timeout=5_000) as asked:
            leave()
        assert asked.value.type == "beforeunload"
        assert page.url == url
        expect(plan).to_have_value(ONLY_HERE)

    main = page.get_by_role("main")
    stays(main.get_by_role("link", name=_("Teleconsultation"), exact=True).click)
    stays(main.get_by_role("link", name="Voltar à agenda", exact=True).click)
    stays(page.locator('.nav-link[data-module="patients"]').click)
    stays(page.get_by_role("link", name=_("Sign out"), exact=True).click)
    stays(lambda: page.close(run_before_unload=True))
    page.locator(".nav-command").click()
    page.locator("#command-palette-input").fill("Agenda")
    options = page.locator("#command-palette-input-listbox [role=option]")
    stays(options.first.click)
    page.keyboard.press("Escape")
    page.set_viewport_size(TYPING["phone"])
    page.locator(".nav-more-button").click()
    stays(page.locator("#nav-more a.nav-link").first.click)
    if state == "retrying":
        page.unroute("**/ehr/autosave/")
        expect(page.locator("#save-state")).to_have_text(SAVED_TEXT, timeout=40_000)
        assert stored_soap(availability_staff, version)[1]["plan"] == ONLY_HERE
        # Now the server has it: the same link leaves at once.
        page.set_viewport_size(TYPING["desk"])
        click_to_navigate(main.get_by_role("link", name="Voltar à agenda", exact=True))
        return
    page.remove_listener("dialog", dismiss)
    reload_after_the_question(page)
    expect(plan).to_have_value("")


def reload_after_the_question(page: Page) -> None:
    """The browser asks before a reload; going on loads what the server has."""
    page.once("dialog", lambda question: question.accept())
    with page.expect_event("dialog") as asked, expect_document(page):
        page.evaluate("() => location.reload()")
    assert asked.value.type == "beforeunload"


def expect_every_way_asks(page: Page, words: str) -> None:
    """A tool and a link ask, and staying keeps ``words``; then a reload asks."""
    plan = page.locator("#id_plan")
    expect(plan).to_have_value(words)
    page.get_by_role("button", name=_("Attachments"), exact=True).click()
    dialog = page.locator("#context-switch-dialog")
    expect(dialog).to_be_visible()
    dialog.locator("[data-context-keep]").click()
    expect(dialog).to_be_hidden()
    expect(plan).to_have_value(words)
    page.once("dialog", lambda question: question.dismiss())
    with page.expect_event("dialog") as asked:
        page.get_by_role("link", name="Voltar à agenda", exact=True).click()
    assert asked.value.type == "beforeunload"
    expect(plan).to_have_value(words)
    reload_after_the_question(page)


def test_a_tab_that_handed_the_draft_over_is_still_asked(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Its text was stored first; what came later stands only on the page."""
    holder = note_context.new_page()
    version = open_draft(holder, renewal_base_url, availability_staff, "2035-09-11")
    holder.locator("#id_plan").fill("Primeira aba")
    expect(holder.locator("#save-state")).to_have_text(SAVED_TEXT)
    asker = note_context.new_page()
    goto_settled(asker, holder.url)
    asker.locator("#id_plan").fill("Segunda aba")
    asker.locator("[data-request-handover]").click()
    expect(asker.locator("#lock-panel")).to_be_hidden()
    # The words of the tab that asks are nowhere else, so they are asked about.
    dialog = asker.locator("#context-switch-dialog")
    asker.get_by_role("button", name=_("Attachments"), exact=True).click()
    expect(dialog).to_be_visible()
    dialog.locator("[data-context-keep]").click()
    expect(asker.locator("#id_plan")).to_have_value("Segunda aba")
    # The first tab saves once more, and with that hands the draft over.
    held, plan = hold(holder, "**/ehr/autosave/"), holder.locator("#id_plan")
    with holder.expect_request("**/ehr/autosave/"):
        plan.fill("Primeira aba, última frase")
    expect(holder.locator("#save-state")).to_have_attribute("data-state", "saving")
    plan.fill("Primeira aba, última frase, e mais")
    held[0].continue_()
    expect(plan).to_have_attribute("readonly", "")
    expect(holder.locator("#save-state")).to_have_attribute(
        "data-state", "locked-by-other"
    )
    soap = stored_soap(availability_staff, version)[1]
    assert soap["plan"] == "Primeira aba, última frase"
    expect_every_way_asks(holder, "Primeira aba, última frase, e mais")
    expect(plan).to_have_value("Primeira aba, última frase")


def test_one_person_writes_on_after_saving_and_after_coming_back(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Each page is a new one, and the page before it is gone. A second tab is not."""
    page, staff = note_context.new_page(), availability_staff
    version = open_draft(page, renewal_base_url, staff, "2035-10-04")
    note_url, status = page.url, "#save-state"
    page.clock.install()

    def write(tab: Page, words: str) -> int:
        """Let the tab save by itself, and return the server's answer to it."""
        tab.locator("#id_plan").fill(words)
        return autosave_after_pause(tab).status

    def write_on(words: str) -> None:
        assert write(page, words) == 200
        expect(page.locator(status)).to_have_text(SAVED_TEXT)
        assert stored_soap(staff, version)[1]["plan"] == words

    def look_at_the_attachments() -> None:
        tool = page.get_by_role("button", name=_("Attachments"), exact=True)
        click_to_navigate(tool)
        goto_settled(page, note_url)

    write_on("Primeira frase")
    press(page, "save")
    write_on("Depois de salvar")
    look_at_the_attachments()
    write_on("De volta dos anexos")
    # The page that answers a save has the lock before anybody types on it.
    press(page, "save")
    look_at_the_attachments()
    write_on("De volta, sem uma palavra na resposta")
    other = note_context.new_page()
    goto_settled(other, note_url)
    assert write(other, "Outra aba") == LOCKED
    expect(other.locator(status)).to_have_attribute("data-state", "locked-by-other")
    press(page, "save")
    write_on("A primeira aba continua")
    assert write(other, "Outra aba, de novo") == LOCKED
    assert stored_soap(staff, version)[1]["plan"] == "A primeira aba continua"


def test_a_visit_without_a_note_asks_before_it_closes(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """A closed visit takes no first note. The page asks, without scripts the server."""
    page, staff = note_context.new_page(), availability_staff
    seed(staff, "2035-10-05")
    _sign_in_physician(page, renewal_base_url, staff)
    open_visit(page, renewal_base_url, staff, "2035-10-05")
    question = _(
        "No note has been finalized, and once this visit is closed none can be written."
    )
    close, dialog = 'button[value="close"]', page.locator("#context-switch-dialog")
    # A double click is one press: it opens the question and answers nothing.
    page.locator(close).dblclick()
    expect(dialog).to_contain_text(question)
    assert_seen(dialog.locator("[data-context-discard]"))
    dialog.locator("[data-context-keep]").click()
    expect(dialog).to_be_hidden()
    page.locator(close).focus()
    with held_key(page, "Enter") as repeat:
        expect(dialog).to_be_visible()
        repeat()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    assert visit_state(staff, page) == "open"
    with without_scripts(note_context, page.url) as native:
        click_to_navigate(native.locator(close))
        expect(native.get_by_text(question, exact=True)).to_be_focused()
        assert visit_state(staff, native) == "open"
        click_to_navigate(native.locator(close))
        assert visit_state(staff, native) == "closed"


def test_a_refused_finalization_leads_to_the_empty_section(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """On a phone, where the sentence stands between the field and the saving row."""
    page, staff = note_context.new_page(), availability_staff
    version = open_draft(page, renewal_base_url, staff, "2035-10-06")
    save_words(page, {**SOAP, "plan": ""})
    page.set_viewport_size(TYPING["phone"])
    click_to_navigate(ending_button(page, "finalize"))
    sentence = _("Fill in before finalizing: %(sections)s.") % {"sections": _("Plan")}
    plan = page.locator("#id_plan")
    expect(plan).to_be_focused()
    expect(plan).to_have_accessible_description(re.compile(re.escape(sentence)))
    assert_seen(page.get_by_text(sentence, exact=True))
    assert version_state(staff, version) == "draft"
    page.keyboard.type("Escrito onde o cursor já estava")
    expect(page.locator("#save-state")).to_have_text(SAVED_TEXT)
    click_to_navigate(ending_button(page, "finalize"))
    assert version_state(staff, version) == "finalized"


ENDINGS = ("finalize", "discard")
# Where the words on the page cannot be saved from it, so that only a person can decide.
REFUSED = [("error", "finalize"), ("locked-by-other", "discard")]
SAVING = "Saving… Changes are not confirmed until the server acknowledges them."
RETRYING = "Not saved - retrying"
COMPARE = "Changed in another tab. Nothing was overwritten: compare below."
# What somebody types while the browser waits for the next page. The console tells it,
# for Chromium answers no question about a page that has sent a form.
TELL_TYPED_JS = """() => document.addEventListener("input", (event) =>
  console.log("typed " + event.target.value))"""
# The corners and the middle of a field that something else covers.
COVERED_JS = """(field) => {
  const {left, right, top, bottom} = field.getBoundingClientRect();
  const points = [[left + 3, top + 3], [right - 3, top + 3], [left + 3, bottom - 3],
    [(left + right) / 2, (top + bottom) / 2]];
  return points.filter(([x, y]) => document.elementFromPoint(x, y) !== field);
}"""


def version_state(staff: dict[str, str], version: str) -> str:
    """Whether the server has the note as a draft, finalized or discarded."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT state FROM clinic_app.ehr_clinicaldocumentversion WHERE id=%s",
            [version],
        ).fetchone()
        assert row is not None
        return str(row[0])


def saved_note(page: Page, base: str, staff: dict[str, str], day: str) -> str:
    """A draft whose four sections the server has, as revision 2."""
    version = open_draft(page, base, staff, day)
    save_words(page, SOAP)
    return version


def hold(page: Page, url: str, method: str = "POST") -> list[Route]:
    """Leave these requests without an answer until the test gives one."""
    held: list[Route] = []

    def keep(route: Route) -> None:
        if route.request.method == method:
            held.append(route)
        else:
            route.continue_()

    page.route(url, keep)
    return held


def departures(page: Page) -> list[Request]:
    """Every page that the browser asks for from now on."""
    left: list[Request] = []

    def note(request: Request) -> None:
        if request.is_navigation_request():
            left.append(request)

    page.on("request", note)
    return left


@contextmanager
def still_a_draft(staff: dict[str, str], version: str) -> Iterator[None]:
    """Whatever the page shows in the end, the database has the last word."""
    try:
        yield
    finally:
        assert version_state(staff, version) == "draft"


def ending_button(page: Page, action: str) -> Locator:
    return page.locator(f'#finalize-form button[value="{action}"]')


def expect_line(dialog: Locator, line: str | re.Pattern[str], *, ready: bool) -> None:
    """The dialog shows how the note stands, and its button waits for "Salvo"."""
    expect(dialog.locator(".dialog-body")).to_have_text(line)
    expect(dialog.locator("[data-context-discard]")).to_be_enabled(enabled=ready)


def expect_ended(
    page: Page,
    staff: dict[str, str],
    version: str,
    *,
    action: str,
    note: tuple[int, dict[str, str]],
) -> None:
    """The note ended with exactly this revision; a discarded one keeps no text."""
    if action == "finalize":
        ended = page.locator("[data-version]")
        expect(ended).to_have_attribute("data-state", "finalized")
        assert stored_soap(staff, version) == note
    else:
        expect(page.locator("#template-id")).to_be_visible()
        assert version_state(staff, version) == "discarded"
        assert stored(staff, version) == (note[0], "")


@pytest.mark.parametrize(
    ("action", "answer"),
    [("finalize", "escape"), ("finalize", "none"), ("discard", "back")],
)
def test_an_ending_never_waits_for_a_save_and_runs_by_itself(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    action: str,
    answer: str,
) -> None:
    """Pressed while a save is under way that fails, and again before the next try."""
    page, staff = note_context.new_page(), availability_staff
    day = 1 + ["back", "escape", "none"].index(answer)
    version = saved_note(page, renewal_base_url, staff, f"2035-12-{day:02}")
    button, dialog = (
        ending_button(page, action),
        page.locator("#context-switch-dialog"),
    )
    left, held = departures(page), hold(page, f"**{AUTOSAVE}")
    page.clock.install()
    paused(page)
    with page.expect_request(f"**{AUTOSAVE}"):
        page.locator("#id_plan").fill(ONLY_HERE)
        page.clock.fast_forward(1500)
    button.click()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    held.pop().abort()
    status = page.locator("#save-state")
    expect(status).to_have_attribute("data-state", "retrying")
    with page.expect_request(f"**{AUTOSAVE}"):
        button.press("Space")
        expect(dialog).to_be_visible()
        if answer == "back":
            dialog.locator("[data-context-keep]").click()
        elif answer == "escape":
            page.keyboard.press("Escape")
        page.clock.fast_forward(30_000)
    expect(dialog).to_be_visible(visible=answer == "none")
    if answer == "none":
        expect_line(dialog, _(RETRYING), ready=False)
    held.pop().continue_()
    expect(status).to_have_text(SAVED_TEXT)
    # The server has the words, and nobody has said that the note is to end.
    saved = {**SOAP, "plan": ONLY_HERE}
    assert stored_soap(staff, version) == (3, saved)
    assert version_state(staff, version) == "draft"
    assert left == []
    # Now it ends by one press: here, or in the dialog that is still open.
    if answer == "none":
        expect_line(dialog, SAVED_TEXT, ready=True)
        button = dialog.locator("[data-context-discard]")
    click_to_navigate(button)
    expect_ended(page, staff, version, action=action, note=(3, saved))


def test_a_save_under_way_ends_before_the_note_does(
    note_context: BrowserContext,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    """The dialog says how far the words are, and waits with its button for them."""
    page, staff = note_context.new_page(), availability_staff
    version = saved_note(page, renewal_base_url, staff, "2035-11-18")
    page.set_viewport_size(TYPING["phone"])
    held = hold(page, f"**{AUTOSAVE}")
    with page.expect_request(f"**{AUTOSAVE}"):
        page.locator("#id_plan").fill("Última frase ditada")
    ending_button(page, "finalize").click()
    dialog = page.locator("#context-switch-dialog")
    expect(dialog.locator(".dialog-title")).to_have_text("Finalizar nota?")
    expect_line(dialog, _(SAVING), ready=False)
    back = dialog.locator("[data-context-keep]")
    expect(back).to_have_text(BACK)
    expect(back).to_be_focused()
    stood = element_box(back)
    page.screenshot(path=renewal_artifact_root / "ending-saving.png")
    held[0].continue_()
    expect_line(dialog, SAVED_TEXT, ready=True)
    # A thumb on its way back does not find the other button there.
    assert element_box(back) == stood
    page.screenshot(path=renewal_artifact_root / "ending-saved.png")
    assert version_state(staff, version) == "draft"
    click_to_navigate(dialog.locator("[data-context-discard]"))
    saved = {**SOAP, "plan": "Última frase ditada"}
    expect_ended(page, staff, version, action="finalize", note=(3, saved))


def test_the_words_go_out_on_the_way_to_an_ending(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Before the pause after typing has ended, so mostly there is nothing to ask."""
    page, staff = note_context.new_page(), availability_staff
    version = saved_note(page, renewal_base_url, staff, "2035-12-07")
    page.clock.install()
    paused(page)
    status, button = page.locator("#save-state"), ending_button(page, "finalize")
    # High enough that nothing scrolls, so that the pointer can rest on the button.
    page.set_viewport_size({"width": 1280, "height": 1400})
    expect(button).to_be_in_viewport(ratio=1)

    def rest() -> None:
        """The pointer has been there all the time, so only the press itself counts."""
        page.mouse.down()
        page.mouse.up()

    for revision, reach in enumerate((button.focus, button.hover, rest), start=3):
        page.locator("#id_plan").fill(f"Frase {revision}")
        expect(status).to_have_attribute("data-state", "unsaved")
        with page.expect_response(is_autosave):
            reach()
        expect(status).to_have_text(re.compile(rf"revisão {revision}\)"))
    click_to_navigate(
        page.locator("#context-switch-dialog").locator("[data-context-discard]")
    )
    note = (5, {**SOAP, "plan": "Frase 5"})
    expect_ended(page, staff, version, action="finalize", note=note)


def test_a_newer_version_takes_the_question_back(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Discarding now would take a text along that this page has never shown."""
    page, staff = note_context.new_page(), availability_staff
    version = saved_note(page, renewal_base_url, staff, "2035-12-08")
    held = hold(page, f"**{AUTOSAVE}")
    with page.expect_request(f"**{AUTOSAVE}"):
        page.locator("#id_plan").fill(ONLY_HERE)
    ending_button(page, "discard").click()
    dialog = page.locator("#context-switch-dialog")
    expect(dialog).to_be_visible()
    newer = {"plan": "Plano salvo em outra aba"}
    with without_scripts(note_context, page.url) as other:
        save_words(other, newer)
    held[0].continue_()
    expect_line(dialog, _(COMPARE), ready=False)
    dialog.locator("[data-context-keep]").click()
    expect(page.locator("#conflict-panel")).to_be_visible()
    expect(page.locator("#conflict-title")).to_be_focused()
    expect_final_actions(page, offered=False)
    expect(page.locator("#id_plan")).to_have_value(ONLY_HERE)
    assert version_state(staff, version) == "draft"
    assert stored_soap(staff, version) == (3, {**SOAP, **newer})


def press_and_be_asked(page: Page, action: str) -> Locator:
    """The page's dialog asks in the name of the button, and stays by default."""
    button = ending_button(page, action)
    name = button.inner_text().strip()
    button.click()
    dialog = page.locator("#context-switch-dialog")
    expect(dialog).to_be_visible()
    expect(dialog.locator(".dialog-title")).to_have_text(f"{name}?")
    words = f"{HELD} {SAVE_IN_NOTE}" if action == "finalize" else SAVE_IN_NOTE
    expect_line(dialog, words, ready=True)
    expect(dialog.locator("[data-context-discard]")).to_have_text(name)
    back = dialog.locator("[data-context-keep]")
    expect(back).to_have_text(BACK)
    expect(back).to_be_focused()
    return dialog


@pytest.mark.parametrize("ending", REFUSED, ids="-".join)
def test_the_page_asks_before_a_note_ends_without_the_words_on_it(
    note_context: BrowserContext,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    ending: tuple[str, str],
) -> None:
    page, staff, (state, action) = note_context.new_page(), availability_staff, ending
    day = 10 + REFUSED.index(ending)
    version = saved_note(page, renewal_base_url, staff, f"2035-11-{day}")
    browser_asked: list[str] = []

    def note(question: Dialog) -> None:
        browser_asked.append(question.type)
        question.accept()

    page.on("dialog", note)
    drop_saves(page, state)
    url = page.url
    dialog = press_and_be_asked(page, action)
    keep = dialog.locator("[data-context-keep]")
    if state == "locked-by-other":
        for size in ("desk", "phone"):
            page.set_viewport_size(TYPING[size])
            assert_seen(dialog.locator("[data-context-discard]"))
            page.screenshot(path=renewal_artifact_root / f"ask-{action}-{size}.png")
    keep.click()
    expect(dialog).to_be_hidden()
    # Nothing changed: the words, what the page says of them, and the draft.
    assert page.url == url
    expect(page.locator("#id_plan")).to_have_value(ONLY_HERE)
    expect(page.locator("#save-state")).to_have_attribute("data-state", state)
    expect(page.locator("[data-version]")).to_have_attribute("data-state", "draft")
    assert stored_soap(staff, version) == (2, SOAP)
    # A way out of the patient still asks in its own words.
    page.get_by_role("button", name=_("Attachments"), exact=True).click()
    expect(dialog).to_be_visible()
    expect(dialog.locator(".dialog-title")).to_have_text(_(LEAVE))
    expect(dialog.locator(".dialog-body")).to_have_text(KEEP_PATIENT)
    discard = dialog.locator("[data-context-discard]")
    expect(discard).to_have_text(_("Discard changes"))
    expect(discard).to_be_enabled()
    expect(keep).to_have_text(KEEP)
    keep.click()
    expect(dialog).to_be_hidden()
    press_and_be_asked(page, action)
    if state == "error":
        # The browser's own Stop on the way out: the save button brings the page back.
        held, there = hold(page, "**/encounter/"), element_box(discard)
        with page.expect_request("**/encounter/"):
            page.mouse.click(there["x"] + 20, there["y"] + 20)
        note_context.cookies()
        held.pop().abort("aborted")
        page.unroute("**/encounter/")
        with page.expect_response(is_autosave):
            page.locator('button[value="save"]').click()
        expect(page.locator("#save-state")).to_have_attribute("data-state", state)
        expect(page.locator("#id_plan")).to_be_editable()
        press_and_be_asked(page, action)
    click_to_navigate(discard)
    # The version that was saved, as the question said; no save came in between.
    expect_ended(page, staff, version, action=action, note=(2, SOAP))
    assert browser_asked == []


def where_both_lie(
    page: Page, button: Locator, there: FloatRect
) -> tuple[float, float]:
    """Scroll the page's button to where a dialog puts one; return a point of both."""
    page.evaluate("(y) => scrollBy(0, y)", element_box(button)["y"] - there["y"])
    here = element_box(button)
    x = (max(here["x"], there["x"]) + there["x"] + there["width"]) / 2
    y = there["y"] + there["height"] / 2
    assert here["x"] < x < here["x"] + here["width"], (here, there)
    assert here["y"] < y < here["y"] + here["height"], (here, there)
    return x, y


def test_the_second_click_of_a_double_click_presses_nothing(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """It meets what the first one has opened, or what stood under it."""
    page, staff = note_context.new_page(), availability_staff
    version = saved_note(page, renewal_base_url, staff, "2035-12-09")
    left, discard = departures(page), ending_button(page, "discard")
    drop_saves(page, "locked-by-other")
    dialog = page.locator("#context-switch-dialog")
    answers: dict[str, ViewportSize] = {
        "discard": {"width": 1280, "height": 900},
        "keep": {"width": 1920, "height": 1000},
    }
    for answer, size in answers.items():
        page.set_viewport_size(size)
        discard.click()
        there = element_box(dialog.locator(f"[data-context-{answer}]"))
        dialog.locator("[data-context-keep]").click()
        expect(dialog).to_be_hidden()
        x, y = where_both_lie(page, discard, there)
        if answer == "discard":
            page.mouse.dblclick(x, y)
            expect(dialog).to_be_visible()
            dialog.locator("[data-context-keep]").click()
            continue
        # The words are saved while the dialog is open: under it, one press discards.
        page.unroute("**/ehr/autosave/")
        page.mouse.click(x, y)
        expect_line(dialog, SAVED_TEXT, ready=True)
        page.mouse.dblclick(x, y)
        expect(dialog).to_be_hidden()
    expect(page.locator("#save-state")).to_have_text(SAVED_TEXT)
    assert left == []
    assert version_state(staff, version) == "draft"
    assert stored_soap(staff, version) == (3, {**SOAP, "plan": ONLY_HERE})


# The console tells that a tap has arrived, and as which click the browser counts it.
TELL_CLICKS_JS = """window.addEventListener("click", (event) =>
  console.log("click " + event.detail), true)"""


def tap(page: Page, x: float, y: float) -> None:
    """Tap so that the browser takes it for a first click, as Safari does every time."""
    with page.expect_console_message(lambda message: message.text == "click 1"):
        tap_by_page_clock(page, x, y)


def test_a_double_tap_is_one_press(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Its second tap meets the button that ends the note, behind "Voltar à nota"."""
    signed_in, staff = note_context.new_page(), availability_staff
    version = saved_note(signed_in, renewal_base_url, staff, "2035-12-20")
    browser = note_context.browser
    assert browser is not None
    with note_window(browser, signed_in, script=True, touch=True) as page:
        page.set_viewport_size(TYPING["phone"])
        page.add_init_script(TELL_CLICKS_JS)
        goto_settled(page, signed_in.url)
        page.clock.install()
        paused(page)
        plan, button = page.locator("#id_plan"), ending_button(page, "finalize")
        dialog = page.locator("#context-switch-dialog")
        held = hold(page, f"**{AUTOSAVE}")
        with page.expect_request(f"**{AUTOSAVE}"):
            plan.fill("Frase 3")
            page.clock.fast_forward(1500)
        plan.blur()
        button.tap()
        back = element_box(dialog.locator("[data-context-keep]"))
        held[0].continue_()
        page.unroute(f"**{AUTOSAVE}")
        expect_line(dialog, SAVED_TEXT, ready=True)
        x, y = where_both_lie(page, button, back)
        # By its place this one is no repeat of the tap that opened the question.
        tap(page, x, y)
        page.clock.fast_forward(450)
        tap(page, x, y)
        with still_a_draft(staff, version):
            expect(dialog).to_be_hidden()
            plan.fill("Frase 4")
            autosave_after_pause(page)
        saved = (4, {**SOAP, "plan": "Frase 4"})
        assert stored_soap(staff, version) == saved
        # A while later the same place takes a press of its own.
        plan.blur()
        x, y = where_both_lie(page, button, back)
        with expect_document(page):
            tap(page, x, y)
        expect_ended(page, staff, version, action="finalize", note=saved)


@contextmanager
def held_key(page: Page, key: str) -> Iterator[Callable[[], None]]:
    """Press a key and keep it down; each call is one more repeat, as of a keyboard."""
    page.keyboard.down(key)
    yield lambda: page.keyboard.down(key)
    page.keyboard.up(key)


# What opens the page's question while the last words are not saved.
OPENERS = {
    "discard": '#finalize-form button[value="discard"]',
    "tool": 'form[action$="/attachments/"] button',
}


@pytest.mark.parametrize("opener", OPENERS)
def test_a_held_key_answers_no_question_and_ends_no_note(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    opener: str,
) -> None:
    """It repeats on what its press has opened, or on the button behind the question."""
    page, staff = note_context.new_page(), availability_staff
    day = 21 + list(OPENERS).index(opener)
    version = saved_note(page, renewal_base_url, staff, f"2035-12-{day}")
    button, plan = page.locator(OPENERS[opener]), page.locator("#id_plan")
    dialog, status = page.locator("#context-switch-dialog"), page.locator("#save-state")
    left, held = departures(page), hold(page, f"**{AUTOSAVE}")
    page.clock.install()
    paused(page)

    def ask(revision: int, how: str) -> None:
        """The question opens over words on their way, and these are saved behind it."""
        with page.expect_request(f"**{AUTOSAVE}"):
            plan.fill(f"Frase {revision}")
            page.clock.fast_forward(1500)
        if how == "pointer":
            button.click()
        else:
            button.focus()
            with held_key(page, how) as repeat:
                repeat()
        expect(dialog.locator("[data-context-keep]")).to_be_focused()
        held.pop().continue_()
        expect(status).to_have_text(re.compile(rf"revisão {revision}\)"))

    def expect_kept(revision: int, focus: Locator) -> None:
        """Behind the question one press would have ended the note, or left it."""
        words = f"Frase {revision}"
        with still_a_draft(staff, version):
            expect(dialog).to_be_hidden()
            expect(focus).to_be_focused()
            expect(plan).to_have_value(words)
            expect(status).to_have_attribute("data-state", "saved")
        assert stored_soap(staff, version) == (revision, {**SOAP, "plan": words})
        assert left == []

    # How the question opens, which key answers it, and where the focus goes back to: in
    # the field that was in use, a held Enter would write empty lines.
    ways = (
        ("Space", "Enter", button),
        ("pointer", "Enter", plan),
        ("Enter", "Space", button),
        ("Enter", "Escape", button),
    )
    for revision, (opens, answers, focus) in enumerate(ways, start=3):
        ask(revision, opens)
        with held_key(page, answers) as repeat:
            repeat()
        expect_kept(revision, focus)
    # The question closes under a key, which repeats on the button and is let go there.
    ask(7, "Enter")
    with held_key(page, "Space") as repeat:
        page.keyboard.press("Escape")
        repeat()
    expect_kept(7, button)
    # A press of its own counts, and an ending goes out once however long it lasts.
    with expect_document(page), held_key(page, "Enter") as repeat:
        if opener in ENDINGS:
            repeat()
    if opener in ENDINGS:
        assert [request.method for request in left].count("POST") == 1
        note = (7, {**SOAP, "plan": "Frase 7"})
        expect_ended(page, staff, version, action=opener, note=note)


def test_a_held_key_saves_once(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Sent again, the same words would meet their own revision and be compared."""
    page, staff = note_context.new_page(), availability_staff
    version = saved_note(page, renewal_base_url, staff, "2035-12-23")
    left, held = departures(page), hold(page, "**/encounter/")
    # Only the button saves: the page's own save waits for its clock.
    page.clock.install()
    paused(page)
    page.locator("#id_plan").fill(ONLY_HERE)
    page.locator('button[value="save"]').focus()
    with expect_document(page), page.expect_request("**/encounter/") as sent:
        with held_key(page, "Enter") as repeat:
            # The first press has gone out before the key repeats on the waiting page.
            assert sent.value.method == "POST"
            repeat()
        held[0].continue_()
    assert [request.method for request in left].count("POST") == 1
    assert stored_soap(staff, version) == (3, {**SOAP, "plan": ONLY_HERE})


@pytest.mark.parametrize("action", ["save", "finalize"])
def test_no_word_is_taken_once_the_note_has_been_sent(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    action: str,
) -> None:
    """The next page is slow, and somebody writes on: these words would be nowhere."""
    page, staff = note_context.new_page(), availability_staff
    day = 10 + ["save", "finalize"].index(action)
    version = saved_note(page, renewal_base_url, staff, f"2035-12-{day}")
    typed: list[str] = []
    page.on("console", lambda message: typed.append(message.text))
    plan = page.locator("#id_plan")
    if action == "save":
        plan.fill("Enviado com o botão")
    page.evaluate(TELL_TYPED_JS)
    # High enough for the field and what stands under the note.
    page.set_viewport_size({"width": 1280, "height": 1400})
    button = page.locator(f'button[value="{action}"]')
    expect(button).to_be_in_viewport(ratio=1)
    there, field = element_box(button), element_box(plan)
    held = hold(page, "**/encounter/")

    def press_it() -> None:
        with page.expect_request("**/encounter/"):
            page.mouse.click(there["x"] + 20, there["y"] + 20)
        # One question to the browser, not to the page: then the request is held.
        note_context.cookies()

    press_it()
    page.mouse.click(field["x"] + 20, field["y"] + 20)
    # One word: in a field that takes none, a space or End would scroll the page.
    page.keyboard.type("mais")
    if action == "save":
        # The browser's own Stop: what was sent stands there and can be sent again.
        held.pop().abort("aborted")
        press_it()
    with expect_document(page):
        held.pop().continue_()
    assert [words for words in typed if words.startswith("typed")] == []
    if action == "save":
        expect(plan).to_have_value("Enviado com o botão")
        saved = {**SOAP, "plan": "Enviado com o botão"}
        assert stored_soap(staff, version) == (3, saved)
        expect(plan).to_be_editable()
    else:
        expect_ended(page, staff, version, action=action, note=(2, SOAP))


TROUBLES = {"offline": None, "signed out": 403, "discarded elsewhere": 412}


@pytest.mark.parametrize("trouble", TROUBLES)
def test_a_save_that_cannot_arrive_does_not_leave_the_page(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    trouble: str,
) -> None:
    """The next page would be the browser's, the sign-in or a refusal, without them."""
    page, staff = note_context.new_page(), availability_staff
    day = 12 + list(TROUBLES).index(trouble)
    version = saved_note(page, renewal_base_url, staff, f"2035-12-{day}")
    plan, status = page.locator("#id_plan"), page.locator("#save-state")
    save, left = page.locator('button[value="save"]'), departures(page)
    if trouble == "offline":
        note_context.set_offline(offline=True)
        plan.fill(ONLY_HERE)
        save.click()
        expect(status).to_have_attribute("data-state", "retrying")
    else:
        if trouble == "signed out":
            other = note_context.new_page()
            goto_settled(other, f"{renewal_base_url}/auth/logout/")
            click_to_navigate(other.locator("main button[type=submit]"))
        else:
            with without_scripts(note_context, page.url) as elsewhere:
                press_in_view(elsewhere, "discard")
        with page.expect_response(is_autosave):
            plan.fill(ONLY_HERE)
        expect(status).to_have_attribute("data-state", "error")
        with page.expect_response(is_autosave) as again:
            save.click()
        assert again.value.status == TROUBLES[trouble]
        expect(status).to_have_attribute("data-state", "error")
        # Reloading or signing in loses the words: the page says so first.
        expect(status).to_have_text(
            _("Not saved. Copy your text before you reload or sign in again.")
            if trouble == "signed out"
            else _("Not saved. This draft can no longer be edited.")
        )
    expect(plan).to_have_value(ONLY_HERE)
    expect(plan).to_be_editable()
    assert left == []
    if trouble == "offline":
        assert stored_soap(staff, version) == (2, SOAP)
        note_context.set_offline(offline=False)
        press(page, "save")
        expect(plan).to_have_value(ONLY_HERE)
        assert stored_soap(staff, version) == (3, {**SOAP, "plan": ONLY_HERE})


@pytest.mark.parametrize("way", ["tool", "link"])
def test_somebody_who_writes_on_while_a_page_loads_stays(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    way: str,
) -> None:
    """All was saved, so nobody was asked; the next page would take the words along."""
    page, staff = note_context.new_page(), availability_staff
    day = 15 + ["tool", "link"].index(way)
    version = saved_note(page, renewal_base_url, staff, f"2035-12-{day}")
    url, main = page.url, page.get_by_role("main")
    control, target, method = {
        "tool": (
            main.get_by_role("button", name=_("Attachments"), exact=True),
            "**/attachments/",
            "POST",
        ),
        "link": (
            main.get_by_role("link", name="Voltar à agenda", exact=True),
            "**/agenda/",
            "GET",
        ),
    }[way]
    held = hold(page, target, method)
    there, field = element_box(control), element_box(page.locator("#id_plan"))
    with page.expect_request(target):
        page.mouse.click(there["x"] + 20, there["y"] + 20)
    page.mouse.click(field["x"] + 20, field["y"] + 20)
    page.keyboard.press("End")
    page.keyboard.type(", e mais")
    held.pop().continue_()
    expect(page.locator("#save-state")).to_have_text(re.compile(r"revisão 3\)"))
    assert page.url == url
    saved = {**SOAP, "plan": f"{SOAP['plan']}, e mais"}
    assert stored_soap(staff, version) == (3, saved)
    # Nothing is open any more, so the same press leaves.
    page.unroute(target)
    click_to_navigate(control)
    assert page.url != url


def test_a_press_meets_its_button_while_a_field_is_in_use(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """On a phone the lines below a field move when it lets go, also under a finger."""
    page = note_context.new_page()
    open_draft(page, renewal_base_url, availability_staff, "2035-12-18")
    page.set_viewport_size(TYPING["phone"])
    drop_saves(page, "locked-by-other")
    button = ending_button(page, "finalize")
    button.scroll_into_view_if_needed()
    expect(page.locator("#id_plan")).to_be_focused()
    there = element_box(button)
    page.mouse.click(there["x"] + 20, there["y"] + 10)
    expect(page.locator("#context-switch-dialog")).to_be_visible()


def test_the_answer_to_a_save_leaves_the_note_free(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """On a narrow phone, right after "Salvar rascunho", before a field is in use."""
    page = note_context.new_page()
    open_draft(page, renewal_base_url, availability_staff, "2035-12-17")
    status = page.locator("#save-state")
    for width in (320, 375, 390):
        page.set_viewport_size({"width": width, "height": 640})
        goto_settled(page, page.url)
        alone = element_box(status)["width"]
        save_words(page, {"plan": f"Plano a {width}"})
        assert_seen(page.get_by_text("Rascunho salvo.", exact=True))
        assert_seen(status)
        assert element_box(status)["width"] == alone, width
        first = page.locator("#id_subjective")
        assert first.evaluate(COVERED_JS) == [], width


def test_a_page_with_the_text_of_the_server_is_no_edit(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = note_context.new_page()
    open_draft(page, renewal_base_url, availability_staff, "2035-10-17")
    url = page.url
    for field, words in SOAP.items():
        page.locator(f"#id_{field}").fill(f"\n{words}\n\n  <b>&amp; segunda linha\n")
    press(page, "save")
    asked: list[Dialog] = []
    page.on("dialog", lambda question: asked.extend([question]))
    tried: list[Route] = []
    page.route("**/ehr/autosave/", lambda route: tried.extend([route]))
    page.clock.install()
    agenda = page.get_by_role("link", name="Voltar à agenda", exact=True)
    for finalized in (False, True):
        if finalized:
            with without_scripts(note_context, url) as other:
                press_in_view(other, "finalize")
        goto_settled(page, url)
        reload_settled(page)
        click_to_navigate(agenda)
        go_back_settled(page)
        state = "finalized" if finalized else "draft"
        note = page.locator("[data-version]")
        expect(note).to_have_attribute("data-state", state)
        if not finalized:
            saved = page.locator("#save-state")
            expect(saved).to_have_attribute("data-state", "saved")
        page.clock.run_for(5_000)
        click_to_navigate(agenda)
    assert tried == []
    assert asked == []


def test_nobody_is_asked_without_need_or_twice(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = note_context.new_page()
    version = open_draft(page, renewal_base_url, availability_staff, "2035-08-24")
    url, asked = page.url, list[str]()

    def note(question: Dialog) -> None:
        asked.append(question.type)
        question.accept()

    page.on("dialog", note)
    agenda = page.get_by_role("link", name="Voltar à agenda", exact=True)
    click_to_navigate(agenda)
    goto_settled(page, url)
    # A tool, after the page's own question was answered.
    drop_saves(page, "locked-by-other")
    page.get_by_role("button", name=_("Attachments"), exact=True).click()
    click_to_navigate(page.locator("[data-context-discard]"))
    page.unroute("**/ehr/autosave/")
    goto_settled(page, url)
    # Saving and finalizing, while the page has text that is not saved.
    for field, words in SOAP.items():
        page.locator(f"#id_{field}").fill(words)
    press(page, "save")
    drop_saves(page, "locked-by-other")
    page.locator('#finalize-form button[value="finalize"]').click()
    click_to_navigate(page.locator("[data-context-discard]"))
    expect(page.locator("[data-version]")).to_have_attribute("data-state", "finalized")
    click_to_navigate(agenda)
    # The page asked once each time; the browser did not ask again.
    assert asked == []
    assert stored_soap(availability_staff, version)[1] == SOAP


def expect_final_actions(page: Page, *, offered: bool) -> None:
    """Finalize and discard use the saved version, so both wait for a safe state."""
    actions = page.locator(FINAL_ACTIONS)
    expect(actions).to_have_count(2)
    for action in actions.all():
        expect(action).to_be_visible(visible=offered)
    # The reason shows with the hold and never without it.
    expect(page.get_by_text(HELD)).to_be_visible(visible=not offered)


@contextmanager
def without_scripts(context: BrowserContext, url: str) -> Iterator[Page]:
    """The same session in a window without JavaScript, which never autosaves."""
    browser = context.browser
    assert browser is not None
    native = browser.new_context(
        locale="pt-BR",
        java_script_enabled=False,
        viewport=TYPING["desk"],
        storage_state=context.storage_state(),
    )
    try:
        page = native.new_page()
        goto_settled(page, url)
        yield page
    finally:
        native.close()


def test_without_javascript_a_refused_or_unsaved_text_is_never_finalized_away(
    note_context: BrowserContext,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    first = note_context.new_page()
    version = open_draft(first, renewal_base_url, availability_staff, "2035-06-17")
    with without_scripts(note_context, first.url) as page:
        expect_final_actions(page, offered=True)
        # Past the browser's own limit, as a tool that pastes text could send it.
        too_long = "Texto que não cabe. " * 1001
        page.locator("#id_plan").evaluate(
            "(field, text) => { field.value = text; }", too_long
        )
        press(page, "save")
        expect(page.locator("#id_plan")).to_have_value(too_long)
        expect_final_actions(page, offered=False)
        summary = page.locator("[data-focus-error]")
        expect(summary).to_be_focused()
        expect(summary).to_have_accessible_description("")
        full_page_screenshot(page, renewal_artifact_root / "encounter-refused.png")
        # The summary leads to the field, and a second refusal back to the summary.
        summary.get_by_role("link").first.click()
        expect(page.locator("#id_plan")).to_be_focused()
        press(page, "save")
        expect(page.locator("[data-focus-error]")).to_be_focused()
        for field, words in SOAP.items():
            page.locator(f"#id_{field}").fill(words)
        press(page, "save")
        expect_final_actions(page, offered=True)
        expect(page.get_by_text("Rascunho salvo.", exact=True)).to_be_visible()
        # Typed and not saved: finalizing now would drop these words.
        state = page.locator("#save-state")
        just_saved = state.evaluate("(line) => getComputedStyle(line).color")
        page.locator("#id_plan").focus()
        page.keyboard.type(" Retorno em 30 dias.")
        for leave_field in (False, True):
            if leave_field:
                page.keyboard.press("Tab")
                expect_final_actions(page, offered=False)
            # It says which version was loaded, not that these words are saved.
            expect(page.get_by_text("Rascunho salvo.", exact=True)).to_be_hidden()
            expect(state).to_have_text(
                re.compile(r"^\s*Último rascunho salvo: versão \d+\.")
            )
            expect(state).not_to_have_css("color", just_saved)
        press(page, "save")
        press_in_view(page, "finalize")
        expect(page.locator("[data-version]")).to_have_attribute(
            "data-state", "finalized"
        )
        expect_tools(page, without=("Review source-linked AI suggestions",))
    # The scripted tab still shows the draft. It cannot be saved any more, so nothing
    # there says to save it first.
    first.locator("#id_plan").fill("Tarde demais")
    expect(first.locator("#save-state")).to_have_attribute("data-state", "error")
    expect_final_actions(first, offered=True)
    revision, content = stored_soap(availability_staff, version)
    assert revision == 3
    assert "Retorno em 30 dias." in content["plan"]


def test_the_comparison_stands_beside_the_note_and_holds_what_is_final(
    note_context: BrowserContext,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page, staff = note_context.new_page(), availability_staff
    version = open_draft(page, renewal_base_url, staff, "2035-06-18")
    with without_scripts(note_context, page.url) as other:
        for field, words in SOAP.items():
            other.locator(f"#id_{field}").fill(words)
        press(other, "save")
    with page.expect_response(is_autosave) as answer:
        page.locator("#id_plan").fill("Plano desta aba")
    assert answer.value.status == 409
    expect_final_actions(page, offered=False)
    heading = page.locator("#conflict-title")
    expect(heading).to_be_focused()
    expect(heading).to_have_accessible_description("")
    assert_seen(heading)
    for width in (1440, 1280, 1024, 390):
        page.set_viewport_size({"width": width, "height": 900})
        note, state, compare = boxes(
            page, "#id_subjective", "#save-state", "#conflict-panel"
        )
        # The state says "compare abaixo": the comparison is below it at any width.
        assert compare["top"] >= state["bottom"], (width, state, compare)
        if width >= 1280:
            assert compare["left"] >= note["right"], (width, note, compare)
            assert compare["top"] < note["bottom"], (width, note, compare)
        capture(page, renewal_artifact_root, "comparison", width)
    assert_reflows(page)
    # Someone who goes back to a field still reads the state, also in a low window.
    for height in (900, 640):
        page.set_viewport_size({"width": 1280, "height": height})
        for field in FIELDS:
            page.locator(f"#id_{field}").focus()
            page.keyboard.press("Control+Home")
            page.keyboard.type("x")
            assert_seen(page.locator("#save-state"))
            page.keyboard.press("Backspace")
    assert stored_soap(staff, version) == (2, SOAP)
    expect(page.locator("#id_plan")).to_have_value("Plano desta aba")
    with page.expect_response(is_autosave) as merged:
        page.locator("[data-merge]").click()
    assert merged.value.status == 200
    expect_final_actions(page, offered=True)
    # Now this tab holds the draft: what is typed in a second one is not saved.
    second = note_context.new_page()
    goto_settled(second, page.url)
    with second.expect_response(is_autosave) as locked:
        second.locator("#id_plan").fill("Texto da aba sem a edição")
    assert locked.value.status == 423
    expect(second.locator("#lock-panel")).to_be_visible()
    # Saving is not possible there, so nothing says to save first.
    expect_final_actions(second, offered=True)


@pytest.mark.parametrize("window", ["desk", "phone-keyboard"])
def test_without_javascript_the_state_stays_in_sight_while_someone_types(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    window: str,
) -> None:
    first = note_context.new_page()
    day = f"2035-06-{24 + list(TYPING).index(window)}"
    open_draft(first, renewal_base_url, availability_staff, day)
    with without_scripts(note_context, first.url) as page:
        page.set_viewport_size(TYPING[window])
        page.locator("#id_subjective").focus()
        for field in FIELDS:
            page.keyboard.type(SOAP[field])
            assert_seen(page.locator("#save-state"))
            in_use = evaluate_js(page, IN_USE_JS)
            assert in_use["id"] == f"id_{field}"
            assert not in_use["covered"], (window, in_use)
            page.keyboard.press("Tab")


def test_a_browser_that_cannot_tell_offers_what_the_page_always_offered(
    note_context: BrowserContext,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    first = note_context.new_page()
    open_draft(first, renewal_base_url, availability_staff, "2035-06-29")

    def without_has(route: Route) -> None:
        sheet = route.fetch()
        route.fulfill(response=sheet, body=sheet.text().replace(":has(", ":no-has("))

    with without_scripts(note_context, first.url) as page:
        page.route("**/clinic-os-ehr.css*", without_has)
        reload_settled(page)
        expect_final_actions(page, offered=True)
        page.locator("#id_plan").fill("Sem salvar")
        page.keyboard.press("Tab")
        expect_final_actions(page, offered=True)


# ---------------------------------------------------------------------------
# Every note has the same address, so Back brings the note that was opened last.
# ---------------------------------------------------------------------------

FIRST_NOTE = {field: f"Primeira nota: {field}" for field in FIELDS}
SECOND_NOTE = {field: f"Segunda nota: {field}" for field in FIELDS}
ONLY_TYPED = "Plano digitado e não salvo"


@contextmanager
def note_window(
    browser: Browser, signed_in: Page, *, script: bool, touch: bool = False
) -> Iterator[Page]:
    """A window of the same session, where the test can also stop the saves."""
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        java_script_enabled=script,
        has_touch=touch,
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
SENT_INPUTS_JS = """() => {
  window.sentInputs = [];
  const note = (event) => window.sentInputs.push(event.target.name);
  document.addEventListener("input", note, true);
}"""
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


def never_hides(route: Route) -> None:
    """The stylesheet for a browser that cannot say whether scripts may run."""
    sheet = route.fetch()
    body = sheet.text().replace("(scripting: enabled)", "(unheard-of)")
    route.fulfill(response=sheet, body=body)


@pytest.mark.parametrize("hides", [True, False], ids=["hidden", "cannot-hide"])
def test_words_typed_before_the_script_ran_are_saved(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    hides: bool,
) -> None:
    """Until then nobody can tell what an ending would leave out, so none leaves."""
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        day = "2035-07-15" if hides else "2035-12-19"
        version = new_note(signed_in, base, staff, day, FIRST_NOTE)
        with note_window(browser, signed_in, script=True) as page:
            if not hides:
                page.route("**/clinic-os-ehr.css*", never_hides)
            guard, script = "**/js/patient-context.js*", "**/js/ehr-autosave.js*"
            waiting = {name: hold(page, name, "GET") for name in (guard, script)}
            with page.expect_request(guard), page.expect_request(script):
                goto_settled(page, signed_in.url, wait_until="commit")
            left, finalize = departures(page), ending_button(page, "finalize")
            page.locator("#id_plan").fill(ONLY_TYPED)
            state = page.locator("#save-state")
            expect(state).to_have_attribute("data-state", "saved")
            expect(finalize).to_be_visible(visible=not hides)
            finalize.scroll_into_view_if_needed()
            there = finalize.evaluate(BOX_JS)
            if hides:
                page.mouse.click(there["left"] + 20, there["top"] + 20)
            waiting[guard][0].continue_()
            wait_for_js(page, "() => Boolean(window.ClinicPatientContext)")
            page.mouse.click(there["left"] + 20, there["top"] + 20)
            # A tool and a link ask, although the line is still the one of the server.
            page.get_by_role("button", name=_("Attachments"), exact=True).click()
            dialog = page.locator("#context-switch-dialog")
            expect(dialog).to_be_visible()
            dialog.locator("[data-context-keep]").click()
            page.once("dialog", lambda question: question.dismiss())
            with page.expect_event("dialog") as asked:
                page.get_by_role("link", name="Voltar à agenda", exact=True).click()
            assert asked.value.type == "beforeunload"
            assert left == []
            waiting[script][0].continue_()
            expect(state).to_have_text(SAVED_TEXT)
            expect(finalize).to_be_visible()
        assert version_state(staff, version) == "draft"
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


@pytest.mark.parametrize("note", ["draft", "final"])
def test_words_typed_before_the_guard_ran_stay(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    note: str,
) -> None:
    """Firefox puts the words of a closed tab back only after the script has run."""
    base, staff = renewal_base_url, registered_physician(availability_staff)
    browser = renewal_page.context.browser
    assert browser is not None
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        new_note(
            signed_in, base, staff, f"2035-07-{19 + (note == 'final')}", FIRST_NOTE
        )
        if note == "final":
            press_in_view(signed_in, "finalize")
        typed = {
            "plan" if note == "draft" else "reason": "Digitado antes do script",
            "title": "Episódio desta visita",
        }
        with note_window(browser, signed_in, script=True) as page:
            refuse_saves(page)
            page.add_init_script(UNNAMED_EDITS_ARE_TRUSTED_JS)
            held: list[Route] = []
            script = "**/js/ehr-autosave.js*"
            page.route(script, lambda route: held.extend([route]))
            with page.expect_request(script):
                goto_settled(page, signed_in.url, wait_until="commit")
            for name, words in typed.items():
                page.locator(f'main [name="{name}"]').fill(words)
            page.evaluate(SENT_INPUTS_JS)
            held[0].continue_()
            wait_for_js(page, "() => document.readyState === 'complete'")
            # The autosave hears of the note's own words once, and of nothing else.
            sent = ["plan"] if note == "draft" else []
            assert page.evaluate("() => window.sentInputs") == sent
            undone = browser.browser_type.name == "firefox"
            for name, words in typed.items():
                field = page.locator(f'main [name="{name}"]')
                field.evaluate(UNNAMED_EDIT_JS, ONLY_TYPED)
                expect(field).to_have_value(words if undone else ONLY_TYPED)
    finally:
        signed_in.context.close()


def test_back_and_forward_never_mix_two_notes(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    """Typed in one note and left; the entry in the history now leads to the other."""
    base, staff = renewal_base_url, availability_staff
    browser = renewal_page.context.browser
    assert browser is not None
    days, notes = ("2035-11-20", "2035-11-21"), (FIRST_NOTE, SECOND_NOTE)
    signed_in = browser.new_context(locale="pt-BR", service_workers="block").new_page()
    try:
        _sign_in_physician(signed_in, base, staff)
        versions = [
            new_note(signed_in, base, staff, day, words)
            for day, words in zip(days, notes, strict=True)
        ]
        clinic = f"{base}/scheduling/clinics/{staff['clinic_a']}"
        with note_window(browser, signed_in, script=True) as page:
            page.on("dialog", lambda question: question.accept())
            saves = refuse_saves(page)
            page.clock.install()

            def expect_only(which: int) -> None:
                """The note is the server's, and the page tries to save nothing."""
                note = page.locator("[data-version]")
                expect(note).to_have_attribute("data-version", versions[which])
                assert shown(page) == notes[which]
                state = page.locator("#save-state")
                expect(state).to_have_attribute("data-state", "saved")
                page.clock.run_for(5_000)
                assert saves == []

            for here, there in ((0, 1), (1, 0)):
                # By its address: Firefox gives no words back to a page that followed a
                # pressed button, and then this test could not see the fault there.
                open_visit(signed_in, base, staff, days[here])
                goto_settled(page, f"{clinic}/agenda/")
                goto_settled(page, signed_in.url)
                expect_only(here)
                page.locator("#id_plan").fill(f"{ONLY_TYPED}, {here}")
                go_back_settled(page)
                open_visit(signed_in, base, staff, days[there])
                saves.clear()
                go_forward_settled(page)
                expect_only(there)
                page.locator("#id_plan").fill(f"{ONLY_TYPED}, {there}")
                click_to_navigate(
                    page.get_by_role("link", name="Voltar à agenda", exact=True)
                )
                open_visit(signed_in, base, staff, days[here])
                saves.clear()
                go_back_settled(page)
                expect_only(here)
            for which in (1, 0):
                if which == 0:
                    open_visit(page, base, staff, days[which])
                    expect_only(which)
                press_in_view(page, "finalize")
                note = page.locator("[data-version]")
                expect(note).to_have_attribute("data-version", versions[which])
                expect(note).to_have_attribute("data-state", "finalized")
        assert [stored_soap(staff, version) for version in versions] == [
            (2, words) for words in notes
        ]
    finally:
        signed_in.context.close()
