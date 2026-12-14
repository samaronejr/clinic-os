"""Governed Reports: real browser, native forms, axe, keyboard and reflow."""

from __future__ import annotations

from typing import TYPE_CHECKING

import psycopg
import pytest
from django.utils.translation import gettext
from playwright.sync_api import expect

from renewal.browser._navigation import click_to_navigate, goto_settled
from renewal.browser._page_wait import evaluate_js
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import full_page_screenshot
from renewal.browser.support_managers import seed_ai_admin, set_ai_switches
from renewal.browser.test_encounter import seed
from renewal.browser.test_retention import seed_manager, sign_in_manager

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Page


def _complete_source(staff: dict[str, str]) -> None:
    data = seed(staff, "2035-06-02")
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute("SET ROLE clinic_app")
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true),"
            "set_config('app.current_user_id',%s,true)",
            [staff["organization"], staff["physician_a_id"]],
        )
        for state in ("in_progress", "completed"):
            conn.execute(
                "UPDATE clinic_app.scheduling_appointment SET status=%s WHERE id=%s",
                [state, data["appointment"]],
            )


def _analyst_manager(staff: dict[str, str]) -> dict[str, str]:
    """Seed the reports manager; the opt-in analyst needs both AI switches on."""
    assert set_ai_switches(
        staff,
        seed_ai_admin(staff, "light")["id"],
        global_enabled=True,
        organization_enabled=True,
    ) == {"global": True, "organization": True}
    return seed_manager(staff)


def _native_refresh(page: Page) -> None:
    # Form labels carry Django's label suffix (':'), as duplicate_accessibility matches.
    page.get_by_label(f"{gettext('From')}:", exact=True).fill("02/06/2035")
    page.get_by_label(f"{gettext('Through')}:", exact=True).fill("02/06/2035")
    click_to_navigate(page.locator('button[value="refresh"]'))
    expect(page.locator('[data-report-state="fresh"]')).to_be_visible()


def test_reports_sources_review_boundaries_and_accessibility(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff = availability_staff
    manager = _analyst_manager(staff)
    _complete_source(staff)
    root = renewal_artifact_root / "reports"
    root.mkdir(mode=0o700, exist_ok=True)
    url = f"{renewal_base_url}/reports/clinics/{staff['clinic_a']}/"
    with browser.new_context(
        viewport={"width": 1280, "height": 900}, locale="pt-BR"
    ) as context:
        page = context.new_page()
        sign_in_manager(page, renewal_base_url, staff, manager)
        goto_settled(page, url)
        expect(
            page.get_by_role("heading", name=gettext("Reports"), exact=True)
        ).to_be_visible()
        page.get_by_label(f"{gettext('From')}:", exact=True).fill("02/06/2035")
        page.get_by_label(f"{gettext('Through')}:", exact=True).fill("02/06/2035")
        with page.expect_response(
            lambda response: response.url == url and response.request.method == "POST"
        ):
            page.locator('button[value="refresh"]').click()
        expect(page.locator('[data-report-state="fresh"]')).to_be_visible()
        expect(page.locator("[data-report-focus]").first).to_be_focused()
        expect(page.locator("[data-report-state]")).to_contain_text("0,00 %")
        with page.expect_response(
            lambda response: response.url == url and response.request.method == "POST"
        ):
            page.locator('button[value="drill"]').click()
        expect(
            page.get_by_role("heading", name=gettext("Authorized no-show sources"))
        ).to_be_visible()
        for width in (1280, 640, 375, 320):
            page.set_viewport_size({"width": width, "height": 900})
            assert evaluate_js(
                page, "document.documentElement.scrollWidth <= innerWidth"
            )
            for control in page.locator(
                "#reports-content button, "
                "#reports-content input:not([type=hidden]), "
                "#reports-content select, #reports-content summary"
            ).all():
                if control.is_visible():
                    box = control.bounding_box()
                    assert box is not None
                    # Box sizes are floats: hosted Firefox reported a 44px control
                    # as 44 - 2**-13, one float32 rounding step. Compare at 1/64px,
                    # finer than any engine's layout unit, so a control even one
                    # unit short still fails.
                    assert round(min(box["height"], box["width"]) * 64) / 64 >= 44
            report = check_page(
                page, renewal_base_url, renewal_artifact_root, f"reports-{width}"
            )
            assert report["violations"] == 0
            full_page_screenshot(page, root / f"report-{width}.png")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.locator("#id_metric").focus()
        page.keyboard.press("Tab")
        expect(page.locator("#id_start")).to_be_focused()
        page.emulate_media(reduced_motion="reduce", forced_colors="active")
        assert (
            check_page(
                page, renewal_base_url, renewal_artifact_root, "reports-forced-colors"
            )["violations"]
            == 0
        )
        page.emulate_media(forced_colors="none")
        page.locator("#id_question").fill("show all clinics revenue")
        with page.expect_response(
            lambda response: response.url == url and response.request.method == "POST"
        ) as refused:
            page.locator('button[value="ask"]').click()
        assert refused.value.status == 403
        assert "revenue" not in page.url
    with browser.new_context(
        java_script_enabled=False,
        viewport={"width": 375, "height": 900},
        locale="pt-BR",
    ) as native:
        page = native.new_page()
        sign_in_manager(page, renewal_base_url, staff, manager)
        goto_settled(page, url)
        _native_refresh(page)
        full_page_screenshot(page, root / "native-report.png")


@pytest.mark.parametrize("width", [640, 375])
def test_reports_palette_dismissal_survives_late_search(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR", reduced_motion="reduce") as context:
        _dismiss_during_search(
            context.new_page(), renewal_base_url, availability_staff, width
        )


def _dismiss_during_search(
    page: Page, renewal_base_url: str, staff: dict[str, str], width: int
) -> None:
    sign_in_manager(page, renewal_base_url, staff, seed_manager(staff))
    goto_settled(page, f"{renewal_base_url}/reports/clinics/{staff['clinic_a']}/")
    page.set_viewport_size({"width": width, "height": 900})
    opener = page.locator("#id_metric")
    opener.focus()
    expect(opener).to_be_focused()
    original = opener.element_handle()
    palette = page.locator("#command-palette")
    combo = palette.locator("[role=combobox]")
    # Hold the real, already parsed search result across the first Escape.
    # Aborting fetch alone cannot retract a fulfilled response.
    evaluate_js(
        palette,
        """dialog => {
          const endpoint = dialog.querySelector('[data-combobox-endpoint]')
            .getAttribute('data-combobox-endpoint');
          const parse = Response.prototype.json;
          const gate = new Promise(resolve => { window.releaseSearch = resolve; });
          window.searchReady = new Promise(ready => {
            Response.prototype.json = async function () {
              const rows = await parse.call(this);
              if (this.url === new URL(endpoint, location.href).href) {
                Response.prototype.json = parse;
                ready(rows.length);
                await gate;
              }
              return rows;
            };
          });
        }""",
    )
    page.keyboard.press("Control+k")
    expect(combo).to_be_focused()
    assert evaluate_js(page, "window.searchReady") > 0
    expect(combo).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Escape")
    expect(combo).to_have_attribute("aria-expanded", "false")
    expect(palette).to_be_visible()
    evaluate_js(page, "window.releaseSearch()")
    expect(palette.locator("[aria-busy=true]")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(palette).not_to_be_visible()
    expect(opener).to_be_focused()
    assert evaluate_js(page, "node => node === document.activeElement", original)
