"""Real-browser Clinical Inbox and clinician Today journeys (plan item 32).

Results enter through the real orders workspace, then the inbox acknowledges,
bulk-previews, refreshes and refuses on the runtime role with real middleware,
CSRF, PostgreSQL policies and vendored axe. Hints are dispatched as the same
DOM events the realtime client raises; no timer drives any assertion.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from urllib.parse import parse_qs
from uuid import uuid4

import psycopg
import pytest
from apps.identity.templatetags.clinic_locale import appointment_label
from django.utils.translation import gettext as _
from ops.testing.process_helpers import run_process
from playwright.sync_api import expect

from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import lock_dsn, worker_dsn
from renewal.browser._live_press import press_once
from renewal.browser._live_record import contact_on
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
)
from renewal.browser._page_wait import evaluate_js, wait_for_js
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import element_box, full_page_screenshot
from renewal.browser.results_support import place, seed_result_patient, upload
from renewal.browser.support_managers import seed_ai_admin
from renewal.browser.test_agenda import ROWS, _agenda_path
from renewal.browser.test_availability import (
    _sign_in_physician,
    _sign_in_receptionist,
    availability_staff,
)
from renewal.browser.test_realtime import (
    INBOX_HINTS_JS,
    RECONCILED_JS,
    _grant_inbox,
    _seed_visit,
    _today_scene,
)
from renewal.browser.test_retention import csrf

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import (
        Browser,
        BrowserContext,
        Locator,
        Page,
        Request,
        Route,
    )

__all__ = ("availability_staff",)
DAYS = {1280: "2039-07-12", 768: "2039-07-13", 375: "2039-07-14"}
SUITE = "clinical-inbox"
EMPTY_KEYS = {
    "items",
    "counts",
    "total",
    "overdue",
    "critical",
    "removed",
    "truncated",
    "counts_complete",
}


def _directory(root: Path) -> Path:
    directory = root / SUITE
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def capture(page: Page, root: Path, state: str, width: int) -> None:
    """Retain the rendered surface and reject horizontal page overflow."""
    page.emulate_media(reduced_motion="reduce")
    full_page_screenshot(page, _directory(root) / f"{state}-{width}.png")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def themed(page: Page, root: Path, state: str, width: int) -> None:
    for theme in ("light", "dark"):
        page.locator("html").evaluate(
            "(node, theme) => { node.dataset.theme = theme; }", theme
        )
        capture(page, root, f"{state}-{theme}", width)
    page.locator("html").evaluate("node => { node.dataset.theme = 'light'; }")


def targets(page: Page) -> None:
    for control in page.locator("main button:visible, main a.button:visible").all():
        bounds = element_box(control)
        assert bounds["height"] >= 44, bounds
        assert bounds["width"] >= 44, bounds


def context_for(
    browser: Browser,
    seed: Page,
    *,
    width: int,
    video: Path | None = None,
    javascript: bool = True,
) -> BrowserContext:
    return browser.new_context(
        storage_state=seed.context.storage_state(),
        locale="pt-BR",
        timezone_id="Asia/Tokyo",
        viewport={"width": width, "height": 900},
        java_script_enabled=javascript,
        record_video_dir=str(video) if video is not None else None,
    )


def inbox_url(base_url: str, staff: dict[str, str]) -> str:
    return f"{base_url}/clinics/{staff['clinic_a']}/inbox/"


def source_keys(staff: dict[str, str], data: dict[str, str]) -> list[str]:
    """Owner-side oracle: this patient's source versions, never another test's."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        rows = conn.execute(
            "SELECT v.id FROM clinic_app.orders_resultversion v "
            "JOIN clinic_app.orders_order o ON o.id=v.proposed_order_id "
            "WHERE o.enrollment_id=%s ORDER BY v.created_at",
            [data["enrollment"]],
        ).fetchall()
    assert rows
    return [f"result:{row[0]}" for row in rows]


def results_of(page: Page, keys: list[str]) -> Locator:
    return page.locator(", ".join(f'li[data-inbox-key="{key}"]' for key in keys))


def post(page: Page, url: str, control: Locator) -> int:
    """Observe the real POST for an enhanced or native inbox command."""
    with page.expect_response(
        lambda response: response.url == url and response.request.method == "POST"
    ) as posted:
        control.click()
    return posted.value.status


def upload_results(
    page: Page, base_url: str, staff: dict[str, str], data: dict[str, str], *flags: str
) -> None:
    goto_settled(page, f"{base_url}/clinics/{staff['clinic_a']}/results/")
    place(page, data)
    for flag in flags:
        upload(page, data, flag=flag)


def revoke_care_team(staff: dict[str, str], data: dict[str, str]) -> None:
    """Legal lifecycle transition: revoke the physician's patient scope."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        updated = conn.execute(
            "UPDATE clinic_app.identity_careteammembership SET revoked_at=now() "
            "WHERE user_id=%s AND patient_enrollment_id=%s AND revoked_at IS NULL",
            [staff["physician_a_id"], data["enrollment"]],
        ).rowcount
    assert updated == 1


def decisions(staff: dict[str, str], data: dict[str, str]) -> tuple[list[str], int]:
    """Owner-side oracle: dispositions and releases for this patient's sources."""
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        dispositions = [
            str(row[0])
            for row in conn.execute(
                "SELECT a.disposition FROM clinic_app.orders_resultacknowledgment a "
                "JOIN clinic_app.orders_resultmatch m ON m.version_id=a.version_id "
                "JOIN clinic_app.orders_order o ON o.id=m.order_id "
                "WHERE o.enrollment_id=%s ORDER BY a.disposition",
                [data["enrollment"]],
            ).fetchall()
        ]
        released = conn.execute(
            "SELECT count(*) FROM clinic_app.orders_resultrelease r "
            "JOIN clinic_app.orders_resultmatch m ON m.version_id=r.version_id "
            "JOIN clinic_app.orders_order o ON o.id=m.order_id "
            "WHERE o.enrollment_id=%s",
            [data["enrollment"]],
        ).fetchone()
    assert released is not None
    return dispositions, int(released[0])


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_inbox_acknowledges_a_result_from_the_queue(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff, root = availability_staff, renewal_artifact_root
    data = seed_result_patient(staff, DAYS[width])
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    video = _directory(root) / "video" if width == 1280 else None
    context = context_for(browser, renewal_page, width=width, video=video)
    page = context.new_page()
    url = inbox_url(renewal_base_url, staff)
    try:
        upload_results(page, renewal_base_url, staff, data, "normal", "high")
        keys = source_keys(staff, data)
        response = goto_settled(page, url)
        assert response is not None
        assert response.status == 200
        expect(page.get_by_role("heading", level=1)).to_have_text(_("Clinical Inbox"))
        items = results_of(page, keys)
        expect(items).to_have_count(2)
        normal = items.filter(has=page.locator("input[data-worklist-select]"))
        high = items.filter(has_not=page.locator("input[data-worklist-select]"))
        expect(normal).to_have_count(1)
        expect(high).to_have_count(1)
        expect(normal.locator(".worklist-normal")).to_have_text(_("All values normal"))
        assert page.url == url
        themed(page, root, "queue", width)
        check_page(page, renewal_base_url, root, f"inbox-queue-{width}")
        targets(page)
        high.locator('[name="disposition"]').select_option("follow_up")
        status = post(page, url, high.get_by_role("button", name=_("Acknowledge")))
        assert status == 200
        expect(page.locator("[data-inbox-outcome]")).to_be_focused()
        expect(results_of(page, keys)).to_have_count(1)
        themed(page, root, "acknowledged", width)
        check_page(page, renewal_base_url, root, f"inbox-acknowledged-{width}")
        assert decisions(staff, data) == (["follow_up"], 0)
        page.emulate_media(forced_colors="active", reduced_motion="reduce")
        for reflow_width in (640, 320):
            page.set_viewport_size({"width": reflow_width, "height": 900})
            capture(page, root, f"reflow-from-{width}", reflow_width)
    finally:
        context.close()
        if page.video is not None:
            movie = _directory(root) / "inbox.webm"
            page.video.save_as(movie)
            movie.chmod(0o600)


def test_bulk_acknowledgment_previews_each_normal_result_and_never_releases(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, root = availability_staff, renewal_artifact_root
    data = seed_result_patient(staff, "2039-07-15")
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    page = renewal_page
    page.set_viewport_size({"width": 1280, "height": 900})
    url = inbox_url(renewal_base_url, staff)
    upload_results(page, renewal_base_url, staff, data, "normal", "normal", "critical")
    keys = source_keys(staff, data)
    goto_settled(page, url)
    items = results_of(page, keys)
    expect(items).to_have_count(3)
    # Then: the critical source leads and is never offered for bulk work.
    expect(items.first).to_have_class("worklist-item worklist-item--critical")
    expect(items.first.locator("input[data-worklist-select]")).to_have_count(0)
    board = page.locator("#inbox-board")
    expect(board.get_by_role("button", name=_("Release"))).to_have_count(0)
    expect(board.locator('input[name="action"][value*="release"]')).to_have_count(0)
    normal = items.filter(has=page.locator("input[data-worklist-select]"))
    expect(normal).to_have_count(2)
    for index in range(2):
        # When: the clinician triages with the keyboard and selects with X.
        normal.nth(index).focus()
        page.keyboard.press("x")
        expect(normal.nth(index).locator("input[data-worklist-select]")).to_be_checked()
    status = post(
        page, url, page.get_by_role("button", name=_("Preview selected normal results"))
    )
    assert status == 200
    preview = page.locator("[data-bulk-preview]")
    expect(preview).to_have_attribute("data-bulk-preview", "2")
    expect(preview.locator(".worklist-preview-item")).to_have_count(2)
    for row in preview.locator(".worklist-preview-item").all():
        expect(row.get_by_role("table")).to_contain_text("7,10")
    capture(page, root, "bulk-preview", 1280)
    check_page(page, renewal_base_url, root, "inbox-bulk-preview")
    assert decisions(staff, data) == ([], 0)
    confirm = preview.get_by_role("button", name=_("Acknowledge"))
    assert post(page, url, confirm) == 200
    expect(page.locator("[data-inbox-outcome]")).to_be_focused()
    expect(results_of(page, keys)).to_have_count(1)
    expect(results_of(page, keys).first).to_have_class(
        "worklist-item worklist-item--critical"
    )
    capture(page, root, "bulk-acknowledged", 1280)
    assert decisions(staff, data) == (["no_action", "no_action"], 0)


def test_revoked_item_is_removed_with_a_notice_on_refresh(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, root = availability_staff, renewal_artifact_root
    data = seed_result_patient(staff, "2039-07-16")
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    page = renewal_page
    page.set_viewport_size({"width": 1280, "height": 900})
    url = inbox_url(renewal_base_url, staff)
    upload_results(page, renewal_base_url, staff, data, "normal")
    keys = source_keys(staff, data)
    goto_settled(page, url)
    expect(results_of(page, keys)).to_have_count(1)
    expect(page.locator("[data-inbox-removed]")).to_have_count(0)
    # When: the patient scope is revoked while the item is open on screen.
    revoke_care_team(staff, data)
    with page.expect_response(
        lambda response: response.url == url and response.request.method == "POST"
    ) as refreshed:
        page.evaluate("() => document.body.dispatchEvent(new CustomEvent('rt:inbox'))")
    assert refreshed.value.status == 200
    notice = page.locator("[data-inbox-removed]")
    expect(notice).to_have_attribute("data-inbox-removed", "1")
    expect(notice).to_have_text(
        _("One item was removed or is no longer available to you.")
    )
    expect(results_of(page, keys)).to_have_count(0)
    capture(page, root, "revoked-removed", 1280)
    check_page(page, renewal_base_url, root, "inbox-revoked")


def test_inbox_native_without_javascript(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, root = availability_staff, renewal_artifact_root
    data = seed_result_patient(staff, "2039-07-17")
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(renewal_base_url, staff)
    with context_for(browser, renewal_page, width=375, javascript=False) as context:
        page = context.new_page()
        upload_results(page, renewal_base_url, staff, data, "normal", "low")
        keys = source_keys(staff, data)
        goto_settled(page, url)
        # The list narrows to results, and the filter that did it stays in sight.
        page.locator("#inbox-kind-result").check()
        assert post(page, url, page.locator("#inbox-apply")) == 200
        expect(page.locator("#inbox-kind-result")).to_be_checked()
        assert_seen(page.locator('label[data-inbox-count="result"]'))
        expect(
            page.locator('li[data-worklist-item]:not([data-inbox-kind="result"])')
        ).to_have_count(0)
        low = results_of(page, keys).filter(
            has_not=page.locator("input[data-worklist-select]")
        )
        low.locator('[name="disposition"]').select_option("urgent_review")
        assert post(page, url, low.get_by_role("button", name=_("Acknowledge"))) == 200
        expect(page.locator("[data-inbox-outcome]")).to_be_visible()
        expect(results_of(page, keys)).to_have_count(1)
        revoke_care_team(staff, data)
        refresh = page.locator('button[form="inbox-refresh"]')
        assert post(page, url, refresh) == 200
        expect(page.locator("[data-inbox-removed]")).to_have_attribute(
            "data-inbox-removed", "1"
        )
        expect(results_of(page, keys)).to_have_count(0)
        capture(page, root, "native-no-javascript", 375)
    assert decisions(staff, data) == (["urgent_review"], 0)


def _arrived_today(staff: dict[str, str], patient: str, *, after: int = 0) -> str:
    """Seed an arrived visit at the next database minute; return its id.

    The scheduled insert meets the real future-start guard, and
    ``_today_scene`` keeps that minute hours before clinic-local midnight.
    The booked physician records the arrival, as the shared seed does.
    """
    appointment = str(uuid4())
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        window = conn.execute(
            "SELECT date_trunc('minute', now()) + make_interval(mins => %s), "
            "date_trunc('minute', now()) + make_interval(mins => %s)",
            [after + 1, after + 16],
        ).fetchone()
        assert window is not None
        scope = [staff["organization"], staff["clinic_a"], staff["physician_a_id"]]
        conn.execute(
            "INSERT INTO clinic_app.scheduling_availabilityblock "
            "(id,organization_id,clinic_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now())",
            [str(uuid4()), *scope, *window, str(uuid4()), secrets.token_bytes(32)],
        )
        conn.execute(
            "INSERT INTO clinic_app.scheduling_appointment "
            "(id,organization_id,clinic_id,patient_id,practitioner_id,start_at,end_at,"
            "idempotency_key,create_fingerprint,status,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'scheduled',now(),now())",
            [
                appointment,
                staff["organization"],
                staff["clinic_a"],
                patient,
                staff["physician_a_id"],
                *window,
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
        conn.execute(
            "SELECT set_config('app.current_user_id', %s, true)",
            [staff["physician_a_id"]],
        )
        conn.execute(
            "UPDATE clinic_app.scheduling_appointment SET status='arrived' WHERE id=%s",
            [appointment],
        )
    return appointment


@pytest.mark.parametrize("action", ["mouse", "touch"])
@pytest.mark.parametrize("screen", ["today", "reception"])
def test_live_press_hint_before_request(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    action: str,
    screen: str,
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(has_touch=True) as context:
        context.add_init_script(INBOX_HINTS_JS)
        page = context.new_page()
        if screen == "today":
            later = seed_result_patient(staff, "2039-08-17")
            _arrived_today(staff, later["patient"])
            _sign_in_physician(page, base, staff)
            goto_settled(page, f"{base}/clinics/{staff['clinic_a']}/today/")
            button = page.locator("[data-today-next] button[type=submit]")
        else:
            _sign_in_receptionist(page, base, staff)
            goto_settled(
                page, f"{base}/scheduling/clinics/{staff['clinic_a']}/reception/"
            )
            button = page.locator(".reception-date button")
        if (
            page.locator("[data-realtime-topic]").get_attribute("data-realtime-enabled")
            == "true"
        ):
            wait_for_js(page, RECONCILED_JS)
        stale = page.locator("[data-reception-stale], [data-worklist-stale]")
        expect(stale).to_be_hidden()
        press_once(button, action, hint=True)


def test_live_press_changed_next_record(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    day = _seed_visit(staff, "Sintetico Primeiro")
    later = seed_result_patient(staff, "2039-08-17")
    _arrived_today(staff, later["patient"], after=30)
    browser = renewal_page.context.browser
    assert browser is not None
    with (
        browser.new_context(has_touch=True, service_workers="block") as clinician,
        browser.new_context() as desk,
    ):
        clinician.add_init_script(INBOX_HINTS_JS)
        page, other = clinician.new_page(), desk.new_page()
        _sign_in_physician(page, base, staff)
        _sign_in_receptionist(other, base, staff)
        goto_settled(other, base + _agenda_path(staff, "day", day))
        goto_settled(page, f"{base}/clinics/{staff['clinic_a']}/today/")
        if (
            page.locator("[data-realtime-topic]").get_attribute("data-realtime-enabled")
            == "true"
        ):
            wait_for_js(page, RECONCILED_JS)
        arriving = other.locator(ROWS).filter(has_text="Sintetico Primeiro")
        second = arriving.locator('[name="appointment_id"]').first.input_value()
        start = page.locator("[data-today-next] button[type=submit]")
        with contact_on(start, second, "held"):
            click_to_navigate(arriving.locator('button[value="arrive"]'))
            expect(arriving).to_have_attribute("data-appointment-status", "arrived")


def test_live_press_enter_still_opens_the_same_visit(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    day = _seed_visit(staff, "Sintetico Primeiro")
    later = seed_result_patient(staff, "2039-08-17")
    original = _arrived_today(staff, later["patient"], after=30)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context() as clinician, browser.new_context() as desk:
        page, other = clinician.new_page(), desk.new_page()
        _sign_in_physician(page, base, staff)
        _sign_in_receptionist(other, base, staff)
        goto_settled(other, base + _agenda_path(staff, "day", day))
        goto_settled(page, f"{base}/clinics/{staff['clinic_a']}/today/")
        start = page.locator("[data-today-next] button[type=submit]")
        start.focus()
        arriving = other.locator(ROWS).filter(has_text="Sintetico Primeiro")
        click_to_navigate(arriving.locator('button[value="arrive"]'))
        expect(arriving).to_have_attribute("data-appointment-status", "arrived")
        page.evaluate("document.body.dispatchEvent(new CustomEvent('rt:inbox'))")
        expect(page.locator("[data-worklist-stale]")).to_be_visible()
        expect(start).to_be_focused()
        with (
            page.expect_request(
                lambda r: r.is_navigation_request() and r.method == "POST"
            ) as opened,
            expect_document(page),
        ):
            page.keyboard.press("Enter")
        assert parse_qs(opened.value.post_data or "")["appointment_id"] == [original]


def test_today_shows_next_patient_brief_and_inbox_counts(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    # An isolated clinic whose local day has at least 12 hours left.
    staff, root = _today_scene(availability_staff), renewal_artifact_root
    # The shared seed's own visit is tomorrow, a valid future start; today's
    # arrived visit for the same patient starts at the next database minute.
    data = seed_result_patient(staff, _tomorrow(staff))
    data["appointment"] = _arrived_today(staff, data["patient"])
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    page = renewal_page
    upload_results(page, renewal_base_url, staff, data, "normal")
    url = f"{renewal_base_url}/clinics/{staff['clinic_a']}/today/"
    for width in (1280, 768, 375):
        page.set_viewport_size({"width": width, "height": 900})
        response = goto_settled(page, url)
        assert response is not None
        assert response.status == 200
        expect(page.get_by_role("heading", level=1)).to_have_text(_("Today"))
        expect(page.locator("[data-today-next]")).to_have_attribute(
            "data-today-next", "arrived"
        )
        expect(page.locator(".today-next-name")).to_have_text(data["source_name"])
        brief = page.locator("[data-today-brief]")
        expect(brief).to_have_attribute("data-today-brief", "unavailable")
        expect(brief).to_contain_text(_("Brief unavailable"))
        counts = page.locator('[data-inbox-count="result"] dd')
        assert int(counts.inner_text()) >= 1
        themed(page, root, "today", width)
        check_page(page, renewal_base_url, root, f"today-{width}")
        targets(page)
    # When: J moves to the first appointment and Enter starts its encounter.
    page.keyboard.press("j")
    row = page.locator("li.today-appointment").first
    expect(row).to_be_focused()
    expect(row).to_have_attribute("aria-current", "true")
    with expect_document(page):
        page.keyboard.press("Enter")
    assert "/ehr/clinics/" in page.url
    assert data["appointment"] not in page.url
    goto_settled(page, url)
    expect(
        page.locator(".today-next").get_by_role("button", name=_("Continue encounter"))
    ).to_be_enabled()


LONG_NAME = "Sintetico Maria Aparecida dos Santos Albuquerque Cavalcanti de Oliveira"
# Where the reader is in the board, before and after somebody else changes it.
PLACE_JS = """() => ({
  focus: document.activeElement.id,
  row: (document.querySelector('[data-worklist-item][aria-current]') || {}).id,
  top: Math.round(document.activeElement.getBoundingClientRect().top),
  filters: (document.querySelector('#inbox-filters') || {scrollLeft: 0}).scrollLeft,
})"""


def _keeps_place(page: Page, place: dict[str, object]) -> None:
    """The same focus, row and scrolled filters; the line in hand has not moved."""
    now = page.evaluate(PLACE_JS)
    assert now == {**place, "top": pytest.approx(place["top"], abs=1)}


def _hint(page: Page, url: str) -> None:
    """Raise the hint a committed change raises and wait for the refresh it starts."""
    with page.expect_response(
        lambda response: (
            response.url == url and response.request.headers.get("hx-request") == "true"
        )
    ) as refreshed:
        page.evaluate("() => document.body.dispatchEvent(new CustomEvent('rt:inbox'))")
    assert refreshed.value.status == 200


def _count(page: Page, kind: str) -> int:
    """The number a person sees in this count's own element, and in no other."""
    (seen,) = assert_seen(
        page.locator(
            f'#inbox-board [data-inbox-count="{kind}"] :is(dd, .worklist-count)'
        )
    )
    return int(seen)


def _applied(page: Page, words: list[str]) -> None:
    """In the window as the submit left it: the filters in words, the way back, focus.

    Nothing scrolls first. The clear link and every chosen name are whole.
    """
    names = page.locator("#inbox-applied li")
    expect(names).to_have_count(len(words))
    assert assert_seen(names) == words
    assert_seen(page.locator("#inbox-clear"))
    title = page.locator("#inbox-items-title")
    expect(title).to_be_focused()
    assert_seen(title)
    chosen = page.locator('input[name="kind"]:checked')
    labels = page.locator('label:has(input[name="kind"]:checked)')
    assert labels.count() == chosen.count()
    # The first chosen control stands whole beside the clear link, count included.
    if chosen.count():
        assert_seen(labels.first)


def _apply(page: Page, url: str) -> None:
    """Apply the chosen filters; the submit has moved the focus for the last time."""
    page.evaluate(
        """() => { window.settled = new Promise((done) =>
          document.addEventListener("htmx:afterSettle", done, {once: true})
        ).then(() => true); }"""
    )
    assert post(page, url, page.locator("#inbox-apply")) == 200
    assert evaluate_js(page, "() => window.settled")


def _loaded(page: Page, url: str) -> None:
    response = goto_settled(page, url)
    assert response is not None
    assert response.status == 200


def test_an_arrival_reaches_today_and_the_reader_keeps_their_place(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    root = renewal_artifact_root
    day = _seed_visit(staff, LONG_NAME)
    for turn in range(1, 5):
        _seed_visit(staff, f"Sintetico Hoje {turn}", after=20 * turn)
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = f"{base}/clinics/{staff['clinic_a']}/today/"
    with (
        context_for(browser, renewal_page, width=375) as own,
        browser.new_context(locale="pt-BR") as desk,
    ):
        page, reception = own.new_page(), desk.new_page()
        _loaded(page, url)
        assert_work_starts(page)
        assert_reflows(page)
        # Then: at a desk the next patient and three visits need no scrolling.
        page.set_viewport_size({"width": 1280, "height": 900})
        assert_seen(page.locator(".today-next-name"))
        rows = page.locator("li.today-appointment")
        assert_seen(page.locator("li.today-appointment:nth-child(-n+3) h3"))
        capture(page, root, "today-next", 1280)
        page.set_viewport_size({"width": 375, "height": 640})

        # Given: the hints are open and the third visit is selected.
        page.locator(".worklist-shortcuts > summary").click()
        for _turn in range(3):
            page.keyboard.press("j")
        expect(rows.nth(2)).to_be_focused()
        place = page.evaluate(PLACE_JS)
        assert page.evaluate("scrollY") > 0
        assert place["row"] == place["focus"]

        # When: reception registers the first patient on another screen.
        _sign_in_receptionist(reception, base, staff)
        goto_settled(reception, base + _agenda_path(staff, "day", day))
        arriving = reception.locator(ROWS).filter(has_text=LONG_NAME)
        click_to_navigate(arriving.locator('button[name="action"][value="arrive"]'))
        expect(arriving).to_have_attribute("data-appointment-status", "arrived")
        _hint(page, url)

        # Then: the day shows it, and nothing moved under the reader.
        expect(rows.first).to_have_attribute("data-today-status", "arrived")
        expect(page.locator(".today-next button[type=submit]")).to_be_enabled()
        expect(page.locator("[data-worklist-stale]")).to_be_hidden()
        expect(page.locator(".worklist-shortcuts")).to_have_attribute("open", "")
        expect(rows.nth(2)).to_be_focused()
        _keeps_place(page, place)
        capture(page, root, "today-arrival", 375)


# Every control a keyboard reaches in the board, and whether it belongs to a form.
CONTROLS_JS = """(board) => Array.from(board.querySelectorAll(
  'a[href], button, input, select, summary, textarea, [tabindex]'
)).filter((item) => !item.disabled && item.checkVisibility())
  .map((item) => [item.id, Boolean(item.closest('form'))])"""


NEXT_START = "[data-today-next] button[type=submit]"


def _tomorrow(staff: dict[str, str]) -> str:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        day = conn.execute(
            "SELECT ((now() AT TIME ZONE timezone)::date + 1)::text "
            "FROM clinic_app.identity_clinic WHERE id=%s",
            [staff["clinic_a"]],
        ).fetchone()
    assert day is not None
    return str(day[0])


def test_every_control_on_today_keeps_the_focus_through_an_arrival(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    # Given: a patient who waits, a result to review and a visit still to arrive.
    data = seed_result_patient(staff, _tomorrow(staff))
    _arrived_today(staff, data["patient"])
    day = _seed_visit(staff, LONG_NAME, after=20)
    _sign_in_physician(renewal_page, base, staff)
    upload_results(renewal_page, base, staff, data, "normal")
    browser = renewal_page.context.browser
    assert browser is not None
    url = f"{base}/clinics/{staff['clinic_a']}/today/"
    with (
        context_for(browser, renewal_page, width=1280) as own,
        browser.new_context(locale="pt-BR") as desk,
    ):
        first = own.new_page()
        _loaded(first, url)
        controls = first.locator("#today-board").evaluate(CONTROLS_JS)
        ids = [control for control, _in_form in controls]
        assert all(ids)
        assert len(set(ids)) == len(ids)
        assert {"today-count-result", "today-inbox-open"} < set(ids)
        assert first.locator(NEXT_START).get_attribute("id") in ids
        # One open page for each control, each with the focus on its own.
        pages = [(first, *controls[0])]
        for control, in_form in controls[1:]:
            page = own.new_page()
            _loaded(page, url)
            pages.append((page, control, in_form))
        for page, control, _in_form in pages:
            page.locator(f'[id="{control}"]').focus()

        # When: reception registers the arrival on another screen.
        reception = desk.new_page()
        _sign_in_receptionist(reception, base, staff)
        goto_settled(reception, base + _agenda_path(staff, "day", day))
        arriving = reception.locator(ROWS).filter(has_text=LONG_NAME)
        click_to_navigate(arriving.locator('button[name="action"][value="arrive"]'))
        expect(arriving).to_have_attribute("data-appointment-status", "arrived")

        for page, control, in_form in pages:
            focused = page.locator(f'[id="{control}"]')
            arrival = page.locator("li.today-appointment", has_text=LONG_NAME)
            stale = page.locator("[data-worklist-stale]")
            if in_form:
                # A command in use is never replaced under the finger: the page
                # says that the day changed and shows it once the focus moves on.
                page.evaluate(
                    "() => document.body.dispatchEvent(new CustomEvent('rt:inbox'))"
                )
                expect(stale).to_be_visible()
                expect(arrival).to_have_attribute("data-today-status", "scheduled")
                expect(focused).to_be_focused()
                page.locator(".worklist-shortcuts > summary").focus()
            _hint(page, url)
            expect(arrival).to_have_attribute("data-today-status", "arrived")
            expect(stale).to_be_hidden()
            if not in_form:
                expect(focused).to_be_focused()


def test_the_first_item_leads_and_a_filter_stays_in_sight(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    data = seed_result_patient(staff, "2039-07-20")
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    with context_for(browser, renewal_page, width=375) as own:
        page = own.new_page()
        upload_results(page, base, staff, data, "critical", "normal")
        _loaded(page, url)
        controls = page.locator("#inbox-board").evaluate(CONTROLS_JS)
        assert all(control for control, in_form in controls if not in_form)
        assert_work_starts(page)
        assert_reflows(page)
        # Then: each count is the number of rows a person can find for it.
        rows = page.locator("li[data-worklist-item]")
        late = rows.filter(has=page.get_by_text(_("Overdue"), exact=True))
        assert _count(page, "overdue") == late.count()
        assert (
            _count(page, "critical")
            == rows.and_(page.locator(".worklist-item--critical")).count()
        )
        critical = _count(page, "critical")
        page.locator("#inbox-kind-result").check()
        assert post(page, url, page.locator("#inbox-apply")) == 200
        _applied(page, [_("Results to review")])
        expect(
            rows.and_(page.locator(':not([data-inbox-kind="result"])'))
        ).to_have_count(0)
        assert _count(page, "result") == rows.count()
        assert _count(page, "critical") == critical
        assert_work_starts(page)
        capture(page, renewal_artifact_root, "inbox-filtered", 375)
        # When: more is chosen, by keyboard, with an owner and a due date.
        page.locator("#inbox-kind-draft").check()
        page.locator("#inbox-kind-task").check()
        page.locator("#inbox-owner").select_option("mine")
        page.locator("#inbox-due").select_option("overdue")
        page.locator("#inbox-apply").focus()
        with page.expect_response(
            lambda response: response.url == url and response.request.method == "POST"
        ):
            page.keyboard.press("Space")
        several = [
            _("Results to review"),
            _("Notes to finalize"),
            _("Tasks"),
            _("Assigned to me"),
            f"{_('Due')}: {_('Overdue')}",
        ]
        _applied(page, several)
        expect(page.locator("#inbox-items-title")).to_have_accessible_description(
            re.compile(re.escape(_("Notes to finalize")))
        )
        capture(page, renewal_artifact_root, "inbox-filtered-several", 375)
        # At a desk every chosen control is whole as well.
        page.set_viewport_size({"width": 1280, "height": 900})
        chosen = page.locator('label:has(input[name="kind"]:checked)')
        expect(chosen).to_have_count(3)
        assert_seen(chosen)
        expect(page.locator("#inbox-owner")).to_have_value("mine")
        expect(page.locator("#inbox-due")).to_have_value("overdue")
        click_to_navigate(page.locator("#inbox-clear"))
        expect(page.locator("#inbox-clear, #inbox-applied")).to_have_count(0)
        expect(page.locator('input[name="kind"]:checked')).to_have_count(0)


def test_a_slow_refresh_never_undoes_a_filter(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    staff, base = availability_staff, renewal_base_url
    data = seed_result_patient(staff, "2039-07-22")
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    with browser.new_context(
        storage_state=renewal_page.context.storage_state(),
        locale="pt-BR",
        service_workers="block",
    ) as own:
        page = own.new_page()
        upload_results(page, base, staff, data, "normal")
        held: list[Route] = []

        def hold(route: Route) -> None:
            fields = parse_qs(route.request.post_data or "")
            if fields.get("action") == ["refresh"] and not held:
                held.append(route)
                return
            route.continue_()

        page.route(url, hold)
        with page.expect_request(
            lambda request: (
                request.url == url and "action=refresh" in (request.post_data or "")
            )
        ):
            _loaded(page, url)
            # Without a live stream the page asks for the first time after 30 seconds.
            page.evaluate(
                "() => { document.body.dispatchEvent(new CustomEvent('rt:poll')); }"
            )
        # Given: that refresh, asked before the filter, is still on its way.
        page.locator("#inbox-kind-task").check()
        assert post(page, url, page.locator("#inbox-apply")) == 200
        _applied(page, [_("Tasks")])
        # When: its answer arrives. Then: the page asks again, filter included.
        with page.expect_response(
            lambda response: (
                response.url == url
                and parse_qs(response.request.post_data or "").get("kind") == ["task"]
            )
        ):
            held[0].continue_()
        _applied(page, [_("Tasks")])


# Every text the page's polite region is given, in order.
SPOKEN_JS = """() => {
  window.spoken = [];
  const region = document.querySelector('[data-announcer="polite"]');
  new MutationObserver(() => {
    if (region.textContent) window.spoken.push(region.textContent);
  }).observe(region, {childList: true, characterData: true, subtree: true});
}"""


def _hint_used(page: Page, url: str) -> None:
    """Wait for consumption, not just the arrival of response headers."""
    if url.endswith("/today/"):
        # A held Today board has no counts or timestamp change to observe.
        _hint(page, url)
        _hint(page, url)
        return
    # A held inbox replaces the counts; an unchanged one rewrites the minute.
    # Replacing the entire board detaches both, even within the same minute.
    page.evaluate("""() => {
        const counts = document.querySelector('#inbox-board .worklist-alerts');
        const stamp = document.querySelector('#inbox-board [data-refreshed-at]');
        const minute = stamp.firstChild;
        window.inboxUpdated = () => !counts.isConnected || !minute.isConnected;
    }""")
    _hint(page, url)
    wait_for_js(page, "() => window.inboxUpdated()")


def test_a_critical_result_never_arrives_unnoticed(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    data = seed_result_patient(staff, _tomorrow(staff))
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    say = f"{_('Clinical Inbox')}: {_('Critical')}"
    with (
        context_for(browser, renewal_page, width=375) as own,
        context_for(browser, renewal_page, width=1280) as second,
    ):
        page, other = own.new_page(), second.new_page()
        upload_results(other, base, staff, data, "low", "high", "normal", "normal")
        page.set_viewport_size({"width": 375, "height": 640})
        _loaded(page, url)
        assert _count(page, "critical") == 0
        page.evaluate(SPOKEN_JS)
        rows = page.locator("li[data-worklist-item]")
        # Given: the reader stands at the last value, far below the counts.
        last = page.locator(".worklist-values > summary").last
        last.focus()
        assert page.evaluate("scrollY") > 640
        # When: a critical result arrives from another signed-in session.
        upload_results(other, base, staff, data, "critical")
        _hint(page, url)
        # Then: its count is in the window, said once, and covers nothing in use.
        expect(rows).to_have_count(5)
        assert _count(page, "critical") == 1
        expect(
            page.locator(".worklist-summary [data-inbox-count=critical]")
        ).to_have_class(re.compile("worklist-alert--critical"))
        expect(last).to_be_focused()
        assert_seen(last)
        wait_for_js(page, "() => window.spoken.length === 1")
        assert page.evaluate("window.spoken") == [f"{say} 1"]
        capture(page, renewal_artifact_root, "inbox-critical-arrives", 375)
        # Its link leads to the item, whole below the pinned line.
        page.locator("#inbox-to-critical").click()
        assert_seen(rows.first.locator("h3"))
        expect(rows.first).to_have_class(re.compile("worklist-item--critical"))
        assert page.url == f"{url}#inbox-list"


def test_a_critical_result_shows_while_a_result_is_checked(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    data = seed_result_patient(staff, _tomorrow(staff))
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    say = f"{_('Clinical Inbox')}: {_('Critical')}"
    with (
        context_for(browser, renewal_page, width=375) as own,
        context_for(browser, renewal_page, width=1280) as second,
    ):
        page, other = own.new_page(), second.new_page()
        upload_results(other, base, staff, data, "low", "high", "normal", "normal")
        page.set_viewport_size({"width": 375, "height": 640})
        _loaded(page, url)
        page.evaluate(SPOKEN_JS)
        stale = page.locator("[data-worklist-stale]")
        rows = page.locator("li[data-worklist-item]")
        # Given: a result is checked. A refresh without news claims nothing.
        select = page.locator("input[data-worklist-select]").last
        select.check()
        _hint_used(page, url)
        expect(stale).to_be_hidden()
        # When: a critical result arrives.
        upload_results(other, base, staff, data, "critical")
        _hint_used(page, url)
        # Then: notice and count are in the window; the list and the check wait.
        assert_seen(stale)
        assert _count(page, "critical") == 1
        expect(rows).to_have_count(4)
        expect(select).to_be_checked()
        assert_seen(select)
        # The notice is a status of its own, so nothing is said twice.
        assert page.evaluate("window.spoken") == []
        capture(page, renewal_artifact_root, "inbox-critical-held", 375)
        # A second one, with the notice already there, is said by its count.
        upload_results(other, base, staff, data, "critical")
        _hint_used(page, url)
        assert _count(page, "critical") == 2
        wait_for_js(page, "() => window.spoken.length === 1")
        assert page.evaluate("window.spoken") == [f"{say} 2"]
        # At 400% zoom the room is for the work: neither stays pinned.
        page.set_viewport_size({"width": 320, "height": 225})
        for part in (stale, page.locator(".worklist-summary")):
            expect(part).to_have_css("position", "static")


# Put a control's lower edge ``room`` px above whatever ends the window.
LOWER_EDGE_JS = """(control, room) => {
  const bar = document.querySelector('.has-rail .nav-list');
  const floor = getComputedStyle(bar).position === 'fixed'
    && bar.getBoundingClientRect().top > innerHeight / 2
    ? bar.getBoundingClientRect().top : innerHeight;
  scrollBy({top: control.getBoundingClientRect().bottom - floor + room,
    behavior: 'instant'});
}"""


# Put a control's upper edge this far below the window's.
TOP_JS = """(control, top) => scrollBy({
  top: control.getBoundingClientRect().top - top, behavior: 'instant'})"""


# A control is whole in the window with nothing over it. Works for a list too,
# whose words are its options.
WHOLE_JS = """(control) => {
  const {left, top, right, bottom} = control.getBoundingClientRect();
  const x = (left + right) / 2, y = (top + bottom) / 2;
  const over = [[left + 2, y], [right - 2, y], [x, top + 2], [x, bottom - 2], [x, y]]
    .filter(([a, b]) => !control.contains(document.elementFromPoint(a, b)));
  return {inside: top >= 0 && bottom <= innerHeight, over, top, bottom};
}"""


# The page has not scrolled for three rendering updates in a row.
SETTLED_JS = """() => new Promise((done) => {
  let last = -1, same = 0;
  const look = () => {
    same = scrollY === last ? same + 1 : 0;
    last = scrollY;
    if (same === 3) done(true); else requestAnimationFrame(look);
  };
  requestAnimationFrame(look);
})"""


def _whole(control: Locator) -> None:
    seen = control.evaluate(WHOLE_JS)
    assert seen["inside"], seen
    assert not seen["over"], seen


@pytest.mark.parametrize("size", [(375, 812), (1280, 900)])
def test_the_notice_moves_no_control_in_use(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    size: tuple[int, int],
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    data = seed_result_patient(staff, _tomorrow(staff))
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    with (
        context_for(browser, renewal_page, width=size[0]) as own,
        context_for(browser, renewal_page, width=1280) as second,
    ):
        other = second.new_page()
        upload_results(other, base, staff, data, "low", "normal", "normal", "normal")
        # Given: a field in use at the lower edge, one near the top of the page,
        # a result just ticked and an open table of values, each on its own page.
        cases = (
            ("select[name=disposition]", 1, True),
            ("select[name=disposition]", 0, False),
            ("input[data-worklist-select]", 1, True),
            (".worklist-values > summary", 2, True),
        )
        waiting = []
        for selector, index, lower in cases:
            page = own.new_page()
            page.set_viewport_size({"width": size[0], "height": size[1]})
            _loaded(page, url)
            control = page.locator(selector).nth(index)
            # One scroll for each control: Firefox may end an earlier one after a
            # later one. Past the 16px that a browser itself keeps from the edge.
            control.evaluate("(item) => item.focus({preventScroll: true})")
            ticked = "data-worklist-select" in selector
            if lower and not ticked:
                control.evaluate(LOWER_EDGE_JS, 20)
            else:
                control.evaluate("(item) => item.scrollIntoView({block: 'nearest'})")
            if selector != "select[name=disposition]":
                page.keyboard.press("Space")
            evaluate_js(page, SETTLED_JS)
            _whole(control)
            waiting.append((page, control, element_box(control)["y"]))
        # When: a critical result arrives from another signed-in session.
        upload_results(other, base, staff, data, "critical")
        for page, control, before in waiting:
            _hint_used(page, url)
            # Then: notice and count are there; the control stands where it was, whole.
            assert_seen(page.locator("[data-worklist-stale]"))
            assert _count(page, "critical") == 1
            expect(control).to_be_focused()
            _whole(control)
            assert abs(before - element_box(control)["y"]) <= 1


def test_the_notice_on_today_never_covers_the_start_in_use(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    # Given: a patient who waits and a day longer than a phone's window.
    data = seed_result_patient(staff, _tomorrow(staff))
    _arrived_today(staff, data["patient"])
    for turn in range(1, 6):
        _seed_visit(staff, f"Sintetico Visita {turn}", after=20 * turn)
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = f"{base}/clinics/{staff['clinic_a']}/today/"
    with context_for(browser, renewal_page, width=375) as own:
        page = own.new_page()
        page.set_viewport_size({"width": 375, "height": 812})
        _loaded(page, url)
        start = page.locator(NEXT_START)
        # The starts in the rows lie between the inbox and the next patient.
        page.locator("#today-inbox-open").focus()
        for _stop in range(page.locator("li.today-appointment button").count() + 1):
            page.keyboard.press("Shift+Tab")
        expect(start).to_be_focused()
        evaluate_js(page, SETTLED_JS)
        # When: a refresh brings nothing new while the top edge cuts the button.
        reached = element_box(start)["y"]
        start.evaluate(TOP_JS, -20)
        evaluate_js(page, SETTLED_JS)
        cut = element_box(start)["y"]
        assert cut < 0
        _hint_used(page, url)
        # Then: nothing covers it, so it stays where it was.
        expect(page.locator("[data-worklist-stale]")).to_be_hidden()
        assert abs(element_box(start)["y"] - cut) <= 1

        # When: the day changes while the start button is where the keys put it.
        start.evaluate(TOP_JS, reached)
        evaluate_js(page, SETTLED_JS)
        _seed_visit(staff, LONG_NAME, after=120)
        _hint_used(page, url)
        # Then: the page says so, and the button is whole with nothing over it.
        assert_seen(page.locator("[data-worklist-stale]"))
        expect(start).to_be_focused()
        _whole(start)


@pytest.mark.parametrize("size", [(375, 812), (1280, 900)])
@pytest.mark.parametrize("matches", [True, False])
def test_the_notice_on_a_short_page_keeps_the_control_in_sight(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    size: tuple[int, int],
    *,
    matches: bool,
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    data = seed_result_patient(staff, _tomorrow(staff))
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    with context_for(browser, renewal_page, width=size[0]) as own:
        upload_results(renewal_page, base, staff, data, "normal")
        page = own.new_page()
        page.set_viewport_size({"width": size[0], "height": size[1]})
        _loaded(page, url)
        # Given: a page with one result, or a filter that nothing matches.
        control = page.locator("select[name=disposition]")
        if not matches:
            control = page.locator("#inbox-kind-question")
            control.check()
            _apply(page, url)
        expect(page.locator("li[data-worklist-item]")).to_have_count(int(matches))
        control.focus()
        before = element_box(control)["y"]
        # When: a critical result arrives from another signed-in session.
        upload_results(renewal_page, base, staff, data, "critical")
        _hint_used(page, url)
        # Then: the control in use is whole in the window with the notice above it.
        notice = page.locator("[data-worklist-stale]")
        assert_seen(notice)
        expect(control).to_be_focused()
        _whole(control)
        # Only a page at its end lets it move, and by no more than the notice takes.
        takes, left = notice.evaluate(
            """(item) => {
              const {marginTop, marginBottom} = getComputedStyle(item);
              const root = document.documentElement;
              return [item.offsetHeight + parseFloat(marginTop)
                + parseFloat(marginBottom), root.scrollHeight - innerHeight - scrollY];
            }"""
        )
        moved = element_box(control)["y"] - before
        assert -1 <= moved <= (1 if left >= 1 else takes + 1), (moved, takes, left)


@pytest.mark.parametrize("view", [(375, 812, "200%"), (1280, 900, "100%")])
@pytest.mark.parametrize("pointer", [True, False])
def test_a_ticked_box_stays_uncovered_where_it_was(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    view: tuple[int, int, str],
    *,
    pointer: bool,
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    width, height, text = view
    data = seed_result_patient(staff, _tomorrow(staff))
    _sign_in_physician(renewal_page, base, staff)
    upload_results(renewal_page, base, staff, data, "low", "normal", "normal", "normal")
    for index in range(3):
        for room in (6, 80):
            # A reload would bring back Firefox's ticks and scroll position.
            page = renewal_page.context.new_page()
            page.set_viewport_size({"width": width, "height": height})
            _loaded(page, inbox_url(base, staff))
            page.locator("html").evaluate(
                "(root, size) => { root.style.fontSize = size; }", text
            )
            box = page.locator("input[data-worklist-select]").nth(index)
            if not pointer:
                # Firefox centres what takes the focus, sometimes after the next scroll.
                box.evaluate("(item) => item.focus({preventScroll: true})")
            box.evaluate(LOWER_EDGE_JS, room)
            _whole(box)
            before = element_box(box)
            for ticked in (True, False):
                # When: it is pressed, then pressed again on the same spot.
                if pointer:
                    page.mouse.click(
                        before["x"] + before["width"] / 2,
                        before["y"] + before["height"] / 2,
                    )
                else:
                    page.keyboard.press("Space")
                # Then: the press reached this box, which stands where it was.
                expect(box).to_be_checked(checked=ticked)
                # A refresh with nothing new moves it no more than the press did.
                _hint_used(page, inbox_url(base, staff))
                _whole(box)
                assert abs(element_box(box)["y"] - before["y"]) <= 1
            page.close()


def _free_controls(page: Page, rows: int) -> list[str]:
    """Pin every visible id outside forms; each repeated kind restores by id."""
    board = page.locator("#inbox-board")
    controls = board.evaluate(CONTROLS_JS)
    assert all(control for control, _in_form in controls), controls
    free = [control for control, in_form in controls if not in_form]
    keys: list[str] = board.locator("li[data-worklist-item]").evaluate_all(
        "items => items.map(item => item.dataset.inboxKey)"
    )
    assert len(set(keys)) == rows
    expected = ["inbox-items-title", "inbox-list"]
    if rows:
        # One normal result follows any critical arrivals. Only it is selectable.
        expected.append(f"inbox-select-{keys[-1]}")
        if rows > 1:
            expected.append("inbox-to-critical")
    focused = expected.copy()
    for key in keys:
        expected.extend((f"inbox-item-{key}", f"inbox-values-{key}"))
    assert sorted(free) == sorted(expected)
    # Exercise restoration on the original row as new rows move it down the list.
    if keys:
        focused.extend((f"inbox-item-{keys[-1]}", f"inbox-values-{keys[-1]}"))
    return focused


def test_free_inbox_control_kinds_keep_focus_across_arrivals(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    data = seed_result_patient(staff, _tomorrow(staff))
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    upload_results(renewal_page, base, staff, data, "normal")

    def show(page: Page, kind: str) -> None:
        _loaded(page, url)
        if kind:
            page.locator(f"#inbox-kind-{kind}").check()
            _apply(page, url)

    # One item, none that matches, a filtered list and the full one.
    for kind, rows in (("", 1), ("question", 0), ("result", 3), ("", 4)):
        with context_for(browser, renewal_page, width=1280) as own:
            first = own.new_page()
            show(first, kind)
            expect(first.locator("li[data-worklist-item]")).to_have_count(rows)
            free = _free_controls(first, rows)
            pages = [first, *(own.new_page() for _control in free[1:])]
            for page, control in zip(pages, free, strict=True):
                if page is not first:
                    show(page, kind)
                page.locator(f'[id="{control}"]').focus()
            before = _count(first, "result")
            # When: a result arrives from another session, listed here or not.
            upload_results(renewal_page, base, staff, data, "critical")
            for page, control in zip(pages, free, strict=True):
                _hint(page, url)
                number = page.locator('[data-inbox-count="result"] .worklist-count')
                expect(number).to_have_text(str(before + 1))
                expect(page.locator(f'[id="{control}"]')).to_be_focused()


@pytest.mark.parametrize("font", [True, False])
def test_enlarged_text_never_widens_the_page(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    *,
    font: bool,
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    data = seed_result_patient(staff, _tomorrow(staff))
    visit = _arrived_today(staff, data["patient"])
    _sign_in_physician(renewal_page, base, staff)
    upload_results(renewal_page, base, staff, data, "critical", "low")
    today = f"{base}/clinics/{staff['clinic_a']}/today/"
    # Given: the visit is under way, the state with the longest word.
    with psycopg.connect(staff["dsn"]) as conn:
        for name, value in (
            ("app.current_tenant", staff["organization"]),
            ("app.current_user_id", staff["physician_a_id"]),
        ):
            conn.execute("SELECT set_config(%s,%s,true)", [name, value])
        conn.execute(
            "UPDATE clinic_app.scheduling_appointment SET status='in_progress' "
            "WHERE id=%s",
            [visit],
        )
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(
        storage_state=renewal_page.context.storage_state(),
        locale="pt-BR",
        service_workers="block",
        reduced_motion="reduce",
    ) as own:
        if not font:
            own.route("**/*.woff2", lambda route: route.abort())
        page = own.new_page()
        for name, url in (("today", today), ("inbox", inbox_url(base, staff))):
            for width in (320, 375):
                page.set_viewport_size({"width": width, "height": 812})
                _loaded(page, url)
                page.evaluate(
                    "() => { document.documentElement.style.fontSize = '200%' }"
                )
                takes, room = page.evaluate(
                    """() => new Promise((done) => requestAnimationFrame(() =>
                      requestAnimationFrame(() => done([
                        document.documentElement.scrollWidth,
                        document.documentElement.clientWidth]))))"""
                )
                assert takes <= room, (name, width, font)
                if name == "today":
                    state = page.locator(".today-next .visit-state")
                    state.scroll_into_view_if_needed()
                    (word,) = assert_seen(state)
                    assert word == appointment_label("in_progress")
                    assert_seen(state.locator("svg"))
                capture(page, renewal_artifact_root, f"{name}-text-200-{font}", width)


def test_each_result_shows_and_says_the_flag_of_its_source(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff, base, page = availability_staff, renewal_base_url, renewal_page
    data = seed_result_patient(staff, "2039-07-21")
    _sign_in_physician(page, base, staff)
    page.set_viewport_size({"width": 1280, "height": 900})
    upload_results(page, base, staff, data, "high", "low", "critical", "normal", "")
    keys = source_keys(staff, data)
    _loaded(page, inbox_url(base, staff))
    late, quiet = _("Overdue"), _("All values normal")
    # Per result: the words of its badges and the class of the last one.
    expected = (
        ([late, _("High")], "badge--warning"),
        ([late, _("Low")], "badge--warning"),
        ([_("Critical"), late], "badge--warning"),
        ([late, quiet], "worklist-normal"),
        ([late], "badge--warning"),
    )
    for key, (words, last) in zip(keys, expected, strict=True):
        item = results_of(page, [key])
        badges = item.locator(".worklist-badges > .badge")
        badges.first.scroll_into_view_if_needed()
        # What is seen, each abnormal flag with its glyph.
        assert assert_seen(badges) == words
        expect(badges.last).to_have_class(re.compile(last))
        flagged = words[-1] != quiet
        expect(badges.last.locator("svg")).to_have_count(1 if flagged else 0)
        # What is read out when the row takes the focus, and with its value.
        expect(item).to_have_accessible_name(re.compile(re.escape(" ".join(words))))
        value = item.locator(".worklist-reading")
        expect(value).to_have_count(1 if flagged else 0)
    # No flag is no word about being normal, and the row says that it has none.
    unflagged = results_of(page, keys[-1:])
    expect(unflagged.locator(".worklist-reading")).to_contain_text(_("Not provided"))
    expect(unflagged).not_to_contain_text(quiet)
    # The critical one leads, in the error tint; the quiet one has no fill.
    critical = results_of(page, keys).first
    expect(critical).to_have_attribute("data-inbox-key", keys[2])
    expect(critical.locator(".badge").first).to_have_class("badge badge--error")
    expect(page.locator(".worklist-normal").first).to_have_css(
        "background-color", "rgba(0, 0, 0, 0)"
    )
    capture(page, renewal_artifact_root, "inbox-flags", 1280)


def test_a_decision_elsewhere_keeps_focus_scroll_and_checked_results(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    staff, base = availability_staff, renewal_base_url
    data = seed_result_patient(staff, "2039-07-19")
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = inbox_url(base, staff)
    with (
        context_for(browser, renewal_page, width=375) as own,
        context_for(browser, renewal_page, width=1280) as second,
    ):
        page, other = own.new_page(), second.new_page()
        upload_results(
            other, base, staff, data, "critical", "high", "low", "normal", "normal"
        )
        keys = source_keys(staff, data)
        critical, high, low, checked, _normal = keys
        _loaded(page, url)
        # Given: the reader stands on one result's values, the filters scrolled.
        summary = page.locator(f'[id="inbox-values-{low}"]')
        summary.focus()
        page.locator("#inbox-filters").evaluate("(row) => row.scrollTo(120, 0)")
        place = page.evaluate(PLACE_JS)
        assert place["filters"] == 120
        assert page.evaluate("scrollY") > 0

        def decide(key: str) -> None:
            _loaded(other, url)
            item = results_of(other, [key])
            item.locator('[name="disposition"]').select_option("follow_up")
            done = post(other, url, item.get_by_role("button", name=_("Acknowledge")))
            assert done == 200
            expect(results_of(other, [key])).to_have_count(0)

        # When: the critical result is decided on another screen.
        decide(critical)
        _hint(page, url)
        expect(results_of(page, [critical])).to_have_count(0)
        expect(summary).to_be_focused()
        _keeps_place(page, place)

        # Given: a normal result is checked. When: another one is decided.
        select = page.locator(f'[id="inbox-select-{checked}"]')
        select.check()
        command = page.locator("#inbox-bulk > button")
        decide(high)
        page.evaluate("() => document.body.dispatchEvent(new CustomEvent('rt:inbox'))")
        # Then: the list waits for the reader and says so; the check stays.
        expect(page.locator("[data-worklist-stale]")).to_be_visible()
        expect(select).to_be_checked()
        expect(results_of(page, [high])).to_have_count(1)
        # The review step names exactly the checked result.
        assert post(page, url, command) == 200
        expect(page.locator("[data-bulk-preview]")).to_have_attribute(
            "data-bulk-preview", "1"
        )
        expect(page.locator("[data-preview-key]")).to_have_attribute(
            "data-preview-key", checked
        )
        assert decisions(staff, data) == (["follow_up", "follow_up"], 0)


def _brief_command(
    patch: pytest.MonkeyPatch, dsn: str, *arguments: str
) -> dict[str, str]:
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
        # Playwright's synchronous driver owns this thread's running loop.
        # The bounded async subprocess helper needs its own thread and loop.
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(
                run_process,
                (
                    sys.executable,
                    "-c",
                    "import django; django.setup(); "
                    "from renewal.chart_brief_fixture import main; main()",
                    *arguments,
                ),
                timeout_seconds=60,
            ).result()
    assert result.returncode == 0, result.stderr
    data: dict[str, str] = json.loads(result.stdout)
    return data


def _brief_post(page: Page, button: Locator) -> None:
    with page.expect_response(
        lambda response: (
            response.url.endswith("/chart-assistant/")
            and response.request.method == "POST"
        )
    ) as posted:
        button.click()
    assert posted.value.status == 200


def consent_to_brief(
    patch: pytest.MonkeyPatch, staff: dict[str, str], administrator: str, encounter: str
) -> None:
    result = _brief_command(
        patch,
        staff["dsn"],
        "permission",
        staff["organization"],
        staff["clinic_a"],
        administrator,
        staff["receptionist_id"],
        staff["physician_a_id"],
        encounter,
    )
    assert result == {"status": "consented"}


def _unauthorized_brief(
    page: Page,
    base: str,
    root: Path,
    staff: dict[str, str],
    data: dict[str, str],
) -> None:
    """A signed-in nonclinical principal cannot generate or read this summary."""
    browser = page.context.browser
    assert browser is not None
    invocation = page.locator(
        '#chart-panel input[name="invocation_id"]'
    ).first.input_value()
    protected = (
        data["source_name"],
        data["enrollment"],
        data["encounter"],
        data["marker"],
        invocation,
    )
    with browser.new_context(locale="pt-BR") as context:
        denied = context.new_page()
        _sign_in_receptionist(denied, base, staff)
        url = f"{base}/clinics/{staff['clinic_a']}/chart-assistant/"
        for command in ("generate", "display"):
            refusal = None
            for label, enrollment in (
                ("unknown", str(uuid4())),
                ("unauthorized", data["enrollment"]),
            ):
                fields = {
                    "csrfmiddlewaretoken": csrf(denied),
                    "enrollment_id": enrollment,
                    "surface": "workspace",
                    "command": command,
                    **({"invocation_id": invocation} if command == "display" else {}),
                }
                with (
                    denied.expect_response(
                        lambda response: (
                            response.url == url and response.request.method == "POST"
                        )
                    ) as posted,
                    expect_document(denied),
                ):
                    denied.evaluate(
                        """([url, fields]) => {
                          const form = document.createElement('form');
                          form.method = 'POST'; form.action = url;
                          for (const [name, value] of Object.entries(fields)) {
                            const input = document.createElement('input');
                            input.type = 'hidden'; input.name = name;
                            input.value = value; form.append(input);
                          }
                          document.body.append(form); form.submit();
                        }""",
                        [url, fields],
                    )
                assert posted.value.status == 403
                body = posted.value.text()
                assert all(value not in body for value in protected)
                expect(
                    denied.locator("#chart-panel, [data-chart-citation]")
                ).to_have_count(0)
                expect(
                    denied.get_by_role("heading", name=_("Access unavailable"))
                ).to_be_visible()
                shape = (posted.value.status, denied.locator("main").inner_text())
                if refusal is None:
                    refusal = shape
                else:
                    assert shape == refusal
                    for width in (1280, 375):
                        denied.set_viewport_size({"width": width, "height": 900})
                        capture(denied, root, f"brief-{label}-{command}", width)
    # The authorized browser still sees the same real source after both denials.
    _brief_post(page, page.get_by_role("button", name=_("Recheck source access")).first)
    expect(page.locator('[data-chart-citation="problem"]')).to_contain_text(
        data["marker"]
    )


def _brief_source(
    page: Page, staff: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    encounter = page.locator("[data-encounter]").get_attribute("data-encounter")
    assert encounter
    marker = f"Synthetic protected summary source {str(uuid4()).replace('-', ' ')}"
    assert (
        _brief_command(
            monkeypatch,
            staff["dsn"],
            "source",
            staff["physician_a_id"],
            staff["clinic_a"],
            staff["organization"],
            encounter,
            marker,
        )["status"]
        == "recorded"
    )
    return {"encounter": encounter, "marker": marker}


def _generate_on_today(page: Page, url: str, staff: dict[str, str], root: Path) -> None:
    """S10 has a live broker. Deliver the actual refusal during the press."""
    button = page.get_by_role("button", name=_("Generate pre-visit brief"))
    if not os.environ.get("CLINIC_RENEWAL_REALTIME_REDIS_URL"):
        goto_settled(page, url)
        _brief_post(page, button)
        return
    tickets: list[Route] = []

    def hold(route: Route) -> None:
        tickets.append(route)

    # Render a genuinely eligible page. Withhold the request until the
    # operator withdraws only its live lease, not chart access.
    _grant_inbox(staff, root)
    try:
        page.route("**/rt/stream", hold, times=1)
        with page.expect_request("**/rt/stream"):
            goto_settled(page, url)
        expect(page.locator("[data-worklist]")).to_have_attribute(
            "data-realtime-enabled", "true"
        )
        assert len(tickets) == 1
    finally:
        _grant_inbox(staff, root, revoke=True)
    commands: list[str] = []

    def record(request: Request) -> None:
        if request.url.endswith("/chart-assistant/"):
            commands.append(request.method)

    page.on("request", record)
    try:
        button.hover()
        assert page.locator("[data-realtime-unavailable]").is_hidden()
        with page.expect_response("**/chart-assistant/") as posted:
            page.mouse.down()
            try:
                button.evaluate(
                    "b => Promise.all(b.getAnimations().map(a => a.finished))"
                )
                before = element_box(button)
                with page.expect_response("**/rt/stream") as denied:
                    tickets[0].continue_()
                assert denied.value.status == 403
                expect(page.locator("[data-worklist]")).to_have_attribute(
                    "data-realtime-state", "denied"
                )
                assert page.locator("[data-realtime-unavailable]").is_hidden()
                assert page.locator("[data-worklist-stale]").is_hidden()
                assert element_box(button) == before
            finally:
                page.mouse.up()
    finally:
        page.remove_listener("request", record)
    assert commands == ["POST"]
    assert posted.value.status == 200


def chart_brief_journey(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive the worker-backed Today journey from the agenda worker suite."""
    staff = _today_scene(availability_staff)
    with psycopg.connect(staff["dsn"]) as owner:
        owner.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        day = owner.execute("SELECT (current_date + 1)::text").fetchone()
    assert day is not None
    data = seed_result_patient(staff, str(day[0]))
    data["appointment"] = _arrived_today(staff, data["patient"])
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    page = renewal_page
    url = f"{renewal_base_url}/clinics/{staff['clinic_a']}/today/"
    goto_settled(page, url)
    # A focused form is retained by the realtime worklist refresh. Enter avoids
    # a pointer click being split across replacement of the Today board.
    page.locator(".today-next button[type=submit]").focus()
    with expect_document(page):
        page.keyboard.press("Enter")
    expect(page.locator("[data-encounter]")).to_have_count(1)
    data.update(_brief_source(page, staff, monkeypatch))
    administrator = seed_ai_admin(staff, "light")
    consent_to_brief(monkeypatch, staff, administrator["id"], data["encounter"])
    assert (
        _brief_command(
            monkeypatch,
            staff["dsn"],
            "seed",
            administrator["id"],
            staff["clinic_a"],
            staff["organization"],
        )["status"]
        == "seeded"
    )
    _generate_on_today(page, url, staff, renewal_artifact_root)
    expect(page.locator("#chart-panel")).to_have_attribute(
        "data-chart-state", "generating"
    )
    with psycopg.connect(staff["dsn"]) as owner:
        owner.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        operation = owner.execute(
            "SELECT i.operation_id FROM clinic_app.ai_aiinvocation i "
            "JOIN clinic_app.ai_aiartifact a ON a.id=i.inputs_ref_id "
            "WHERE a.patient_enrollment_id=%s ORDER BY i.created_at DESC LIMIT 1",
            [data["enrollment"]],
        ).fetchone()
    assert operation is not None
    assert (
        _brief_command(monkeypatch, worker_dsn(), "execute", str(operation[0]))[
            "status"
        ]
        == "succeeded"
    )
    _brief_post(page, page.get_by_role("button", name=_("Refresh brief")))
    expect(page.locator("[data-today-brief]")).to_have_attribute(
        "data-today-brief", "ready"
    )
    expect(page.locator('[data-chart-citation="encounter"]')).to_have_count(1)
    expect(page.locator('[data-chart-citation="problem"]')).to_contain_text(
        data["marker"]
    )
    for width in (1280, 375, 320):
        page.set_viewport_size({"width": width, "height": 900})
        themed(page, renewal_artifact_root, "brief", width)
        check_page(page, renewal_base_url, renewal_artifact_root, f"brief-{width}")
        targets(page)
    _unauthorized_brief(page, renewal_base_url, renewal_artifact_root, staff, data)
    page.locator("#chart-question").fill("What allergies does Synthetic Other have?")
    _brief_post(page, page.get_by_role("button", name=_("Ask the chart")))
    expect(page.locator('[data-chart-answer="refused"]')).to_be_visible()
    assert "Synthetic Other" not in page.locator("#chart-panel").inner_text()
    themed(page, renewal_artifact_root, "brief-refused", 320)
    assert _brief_command(monkeypatch, staff["dsn"], "down")["status"] == "unavailable"
    _brief_post(page, page.get_by_role("button", name=_("Generate pre-visit brief")))
    expect(page.locator("#chart-panel")).to_have_attribute(
        "data-chart-state", "unavailable"
    )
    expect(page.locator("#chart-panel")).to_contain_text(_("Brief unavailable"))
    themed(page, renewal_artifact_root, "brief-unavailable", 320)
    with expect_document(page):
        page.locator(".today-next button[type=submit]").click()
    expect(page.locator("[data-encounter]")).to_have_count(1)


def test_a_new_next_patient_never_takes_over_the_focus(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staff, base = _today_scene(availability_staff), renewal_base_url
    # Given: two patients whose charts the physician may ask about; one waits.
    waiting = seed_result_patient(staff, _tomorrow(staff))
    earlier = seed_result_patient(staff, "2039-07-21")
    _arrived_today(staff, waiting["patient"], after=30)
    administrator = seed_ai_admin(staff, "light")["id"]
    clinic = (staff["clinic_a"], staff["organization"])
    _brief_command(monkeypatch, staff["dsn"], "seed", administrator, *clinic)
    _sign_in_physician(renewal_page, base, staff)
    browser = renewal_page.context.browser
    assert browser is not None
    url = f"{base}/clinics/{staff['clinic_a']}/today/"
    with context_for(browser, renewal_page, width=1280) as own:
        # One page for each control of the assistant, with the focus on it.
        pages = []
        for control in ("[data-drawer-toggle]", "[data-drawer-close]"):
            page = own.new_page()
            _loaded(page, url)
            expect(page.locator(".today-next-name")).to_have_text(
                waiting["source_name"]
            )
            page.locator(f"#chart-panel {control}").focus()
            pages.append((page, control, page.locator(NEXT_START).get_attribute("id")))

        # When: a patient with an earlier visit arrives, who is next from now on.
        _arrived_today(staff, earlier["patient"])

        for page, control, start in pages:
            _hint(page, url)
            expect(page.locator(".today-next-name")).to_have_text(
                earlier["source_name"]
            )
            expect(page.locator(f"#chart-panel {control}")).to_be_visible()
            # Then: no key press acts on a patient whom nobody chose.
            assert page.locator(NEXT_START).get_attribute("id") != start
            expect(page.locator("[data-today-next] :focus")).to_have_count(0)
            expect(page.locator("#chart-panel :focus")).to_have_count(0)


def test_receptionist_gets_the_empty_inbox_shape_and_refused_pages(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    data = seed_result_patient(staff, "2039-07-18")
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    upload_results(renewal_page, renewal_base_url, staff, data, "normal")
    api = f"{renewal_base_url}/api/ui/v1/inbox/query/"
    known = [f"result:{uuid4()}"]

    def query(page: Page) -> dict[str, object]:
        csrf = next(
            cookie.get("value", "")
            for cookie in page.context.cookies()
            if cookie.get("name") == "csrftoken"
        )
        response = page.request.post(
            api,
            data=json.dumps({"clinic_id": staff["clinic_a"], "known": known}),
            headers={"Content-Type": "application/json", "X-CSRFToken": csrf},
        )
        assert response.status == 200
        body = response.json()
        assert isinstance(body, dict)
        return body

    working = query(renewal_page)
    assert set(working) == EMPTY_KEYS
    assert working["items"]
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR") as context:
        page = context.new_page()
        _sign_in_receptionist(page, renewal_base_url, staff)
        counts = working["counts"]
        assert isinstance(counts, dict)
        assert query(page) == {
            "items": [],
            "counts": dict.fromkeys(counts, 0),
            "total": 0,
            "overdue": 0,
            "critical": 0,
            "removed": known,
            "truncated": False,
            "counts_complete": True,
        }
        for path in ("inbox", "today"):
            refused = goto_settled(
                page, f"{renewal_base_url}/clinics/{staff['clinic_a']}/{path}/"
            )
            assert refused is not None
            assert refused.status == 403
        nav = page.locator('a[data-module="inbox"]')
        if nav.count():
            click_to_navigate(nav)
            assert "/inbox/" not in page.url
