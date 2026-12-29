"""Todo 70: the public website and help center, as an anonymous visitor sees it.

Every page renders with axe 0 serious/critical, no horizontal overflow and
44px targets at desktop and on two phone profiles. Desktop and mobile captures
go to ``<artifact_root>/website/``. Each rendered claim must match the claims
registry, the pricing slot stays hidden, and the pages keep working with
forced colors, 200% zoom and JavaScript off. On the Chromium leg the
throttled-LCP budget of ``ops.testing.website_perf`` (Lighthouse mobile Slow
4G, 4x CPU, LCP < 2.5 s) holds for every page.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

import pytest
from django.utils import translation
from django.utils.translation import gettext
from ops.testing.website_perf import (
    LCP_BUDGET_MS,
    MOBILE_VIEWPORT,
    PAGES,
    measure_page,
    throttle,
    verdict,
)
from playwright.sync_api import expect

from renewal.browser import a11y_support
from renewal.browser._navigation import expect_document, goto_settled
from renewal.browser._page_wait import wait_for_js
from renewal.browser.engines import (
    MOBILE_PROFILES,
    full_page_screenshot,
    mobile_context,
    selected_engine,
)
from website.test_claims import REGISTRY, load_claims

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import BrowserContext, Page, Route, ViewportSize

OK: Final = 200
NOT_FOUND: Final = 404
MIN_TARGET_PX: Final = 44
ZOOM_200: Final[ViewportSize] = {"width": 640, "height": 450}
DESKTOP: Final[ViewportSize] = {"width": 1440, "height": 900}
NAMES: Final = {
    "/": "home",
    "/product/": "product",
    "/security/": "security",
    "/contact/": "contact",
    "/brand/": "brand",
    "/help/": "help",
    "/help/book-appointment/": "guide-book-appointment",
    "/status/": "status",
}
# Standalone targets only; links inside running text are exempt (WCAG 2.5.8).
TARGETS: Final = (
    ".site-nav a, .site-foot a, .button, .learn-link, .path-link, .guide-link,"
    " .track a, .aside a, .read-toc a, .crumbs a, .band-link, .downloads a"
)
FIRST_VIEWPORTS: Final[list[ViewportSize]] = [
    {"width": 1440, "height": 900},
    {"width": 390, "height": 844},
]
PICTURES: Final = 4
PAGE_IMAGE_BYTES: Final = 300 * 1024
MIN_TEXT_PX: Final = 14
# Shown, whole inside the window, and nothing lies over its corners or centre.
IN_SIGHT_JS: Final = """(selector) => {
  const element = document.querySelector(selector);
  if (!element.checkVisibility({opacityProperty: true, visibilityProperty: true})) {
    return 'hidden';
  }
  const box = element.getBoundingClientRect();
  if (Math.min(box.top, box.left) < 0
      || box.bottom > innerHeight || box.right > innerWidth) {
    return `outside: ${JSON.stringify(box)}`;
  }
  const inset = 8;
  const points = [
    [box.left + inset, box.top + inset], [box.right - inset, box.top + inset],
    [box.left + inset, box.bottom - inset], [box.right - inset, box.bottom - inset],
    [box.left + box.width / 2, box.top + box.height / 2],
  ];
  const covered = points.filter(([x, y]) => {
    const hit = document.elementFromPoint(x, y);
    return !(hit && (element === hit || element.contains(hit)));
  });
  return covered.length ? `covered at ${JSON.stringify(covered)}` : 'in sight';
}"""
STYLED_JS: Final = """() => document.styleSheets.length === 2
  && [...document.fonts].filter((face) => face.status === 'loaded').length >= 2"""
PLACES_JS: Final = """() => [...document.querySelectorAll(
  'h1, h2, .shot, .shot img, .site-foot'
)].map((element) => {
  const box = element.getBoundingClientRect();
  return [element.className, Math.round(box.top + scrollY), Math.round(box.height)];
})"""
OVERFLOW_JS: Final = "() => document.documentElement.scrollWidth - innerWidth"
# Buttons transition their colors; axe must sample the settled state, never a
# frame mid-transition (Firefox can start one while a phone context loads).
SETTLED_STYLES_JS: Final = "() => document.getAnimations().length === 0"
CLAIMS_JS: Final = """() => [...document.querySelectorAll('[data-claim]')].map(
  (element) => [element.dataset.claim, element.textContent.trim().replace(/\\s+/g, ' ')]
)"""
SMALL_TARGETS_JS: Final = """(selector) => [...document.querySelectorAll(selector)]
  .filter((element) => element.getClientRects().length > 0)
  .map((element) => [element.textContent.trim(), element.getBoundingClientRect()])
  .filter(([, box]) => box.height < 44 || box.width < 44)
  .map(([text, box]) => [text, Math.round(box.width), Math.round(box.height)])"""


def _folder(root: Path) -> Path:
    folder = root / "website"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def _capture(page: Page, root: Path, name: str) -> list[str]:
    written = full_page_screenshot(page, _folder(root) / f"{name}.png")
    return [f"website/{path.name}" for path in written]


def _record(report: dict[str, object], entry: dict[str, object]) -> None:
    checks = report["checks"]
    assert isinstance(checks, list)
    checks.append({**entry, "engine": selected_engine()})


def _review(  # noqa: PLR0913 - one page state, its evidence and its report
    page: Page,
    base_url: str,
    root: Path,
    path: str,
    label: str,
    report: dict[str, object],
) -> None:
    response = goto_settled(page, base_url + path, wait_until="load")
    assert response is not None
    assert response.status == OK, path
    wait_for_js(page, SETTLED_STYLES_JS)
    assert page.evaluate(OVERFLOW_JS) <= 0, (path, label)
    assert page.evaluate(SMALL_TARGETS_JS, TARGETS) == [], (path, label)
    axe = a11y_support.check_page(
        page, base_url, root, f"website-{NAMES[path]}-{label}"
    )
    _record(
        report,
        {
            "assertion": "renders, no overflow, 44px targets, axe 0 serious/critical",
            "axe": axe,
            "capture": _capture(page, root, f"{NAMES[path]}-{label}"),
            "surface": path,
            "viewport": label,
        },
    )


@pytest.mark.parametrize("path", list(NAMES))
def test_each_page_on_desktop(
    path: str,
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    browser_report: dict[str, object],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(viewport=DESKTOP, locale="pt-BR")
    try:
        _review(
            context.new_page(),
            renewal_base_url,
            renewal_artifact_root,
            path,
            "desktop",
            browser_report,
        )
    finally:
        context.close()


@pytest.mark.parametrize("profile", sorted(MOBILE_PROFILES))
@pytest.mark.parametrize("path", list(NAMES))
def test_each_page_on_phone_profiles(  # noqa: PLR0913 - fixtures and scene
    path: str,
    profile: str,
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    browser_report: dict[str, object],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    context = mobile_context(browser, profile)
    try:
        page = context.new_page()
        _review(
            page,
            renewal_base_url,
            renewal_artifact_root,
            path,
            profile,
            browser_report,
        )
        assert page.evaluate("innerWidth") == MOBILE_PROFILES[profile].width
    finally:
        context.close()


def test_rendered_claims_match_the_registry_word_for_word(
    renewal_page: Page, renewal_base_url: str, browser_report: dict[str, object]
) -> None:
    claims = {
        claim_id: claim
        for claim_id, claim in load_claims(REGISTRY).items()
        if claim.surface == "pages"
    }
    seen: set[str] = set()
    with translation.override("pt-br"):
        expected = {
            claim.id: " ".join(translation.gettext(claim.claim).split())
            for claim in claims.values()
        }
    for path in ("/", "/product/", "/security/", "/brand/", "/help/", "/status/"):
        goto_settled(renewal_page, renewal_base_url + path, wait_until="load")
        for claim_id, text in renewal_page.evaluate(CLAIMS_JS):
            assert text == expected[claim_id], (path, claim_id)
            seen.add(claim_id)
    assert seen == set(claims)
    _record(
        browser_report,
        {
            "assertion": "every rendered claim is registered with evidence",
            "claims": len(seen),
            "surface": "claims",
        },
    )


def test_keyboard_starts_at_the_skip_link_and_reaches_the_navigation(
    renewal_page: Page, renewal_base_url: str
) -> None:
    goto_settled(renewal_page, renewal_base_url + "/", wait_until="load")
    renewal_page.keyboard.press("Tab")
    skip = renewal_page.locator(".skip-link")
    expect(skip).to_be_focused()
    expect(skip).to_be_in_viewport()
    renewal_page.keyboard.press("Tab")
    expect(renewal_page.locator(".site-brand")).to_be_focused()
    renewal_page.keyboard.press("Tab")
    expect(renewal_page.locator(".site-access")).to_be_focused()
    renewal_page.keyboard.press("Tab")
    product = renewal_page.locator(".site-nav-link").first
    expect(product).to_be_focused()
    assert product.evaluate("e => getComputedStyle(e).outlineStyle") != "none"


@pytest.mark.parametrize("size", FIRST_VIEWPORTS, ids=["desktop", "phone"])
def test_headline_and_product_picture_share_the_first_viewport(
    size: ViewportSize, renewal_page: Page, renewal_base_url: str
) -> None:
    renewal_page.set_viewport_size(size)
    goto_settled(renewal_page, renewal_base_url + "/", wait_until="load")

    assert renewal_page.evaluate(IN_SIGHT_JS, "h1") == "in sight"
    assert renewal_page.evaluate(IN_SIGHT_JS, ".hero .shot img") == "in sight"
    assert renewal_page.evaluate("scrollY") == 0


@pytest.mark.parametrize("size", FIRST_VIEWPORTS, ids=["desktop", "phone"])
def test_pictures_hold_their_place_and_stay_within_their_weight(
    size: ViewportSize, renewal_page: Page, renewal_base_url: str
) -> None:
    renewal_page.set_viewport_size(size)
    held: list[Route] = []
    released: list[Route] = []

    def deliver(route: Route) -> None:
        if released:
            route.continue_()
        else:
            held.append(route)

    weights: dict[str, int] = {}
    renewal_page.route("**/brand/product-*", deliver)
    goto_settled(renewal_page, renewal_base_url + "/", wait_until="domcontentloaded")
    # The styles and both weights are there: from here only pictures can move it.
    wait_for_js(renewal_page, STYLED_JS)
    pictures = renewal_page.locator(".shot img")
    assert pictures.count() == PICTURES
    empty = renewal_page.evaluate(PLACES_JS)

    # Everything held is released at once; later pictures load as they come.
    assert held
    released.extend(held)
    for route in released:
        route.continue_()
    for index in range(PICTURES):
        pictures.nth(index).scroll_into_view_if_needed()
        wait_for_js(
            renewal_page,
            f"() => {{ const image = document.querySelectorAll('.shot img')[{index}];"
            " return image.complete && image.naturalWidth > 0; }",
        )
    assert renewal_page.evaluate(PLACES_JS) == empty

    sources = renewal_page.evaluate(
        "() => [...document.images].map((image) => image.currentSrc)"
    )
    for source in set(sources):
        response = renewal_page.request.get(source)
        assert response.status == OK, source
        weights[source] = len(response.body())
    assert sum(weights.values()) <= PAGE_IMAGE_BYTES, weights


@pytest.mark.parametrize("width", [320, 390, 768, 1440])
@pytest.mark.parametrize("path", list(NAMES))
def test_every_header_leads_to_the_accessibility_block(
    path: str, width: int, renewal_page: Page, renewal_base_url: str
) -> None:
    renewal_page.set_viewport_size({"width": width, "height": 800})
    goto_settled(renewal_page, renewal_base_url + path, wait_until="load")
    link = renewal_page.locator(".site-top .site-access")

    assert renewal_page.evaluate(IN_SIGHT_JS, ".site-access") == "in sight"
    expect(link).to_have_text(gettext("Accessibility"))
    expect(link.locator("svg")).to_be_visible()
    assert link.evaluate("e => parseFloat(getComputedStyle(e).fontSize)") >= MIN_TEXT_PX
    assert renewal_page.evaluate(OVERFLOW_JS) <= 0

    link.focus()
    with expect_document(renewal_page, url="**/contact/#accessibility"):
        renewal_page.keyboard.press("Enter")
    block = renewal_page.locator("#accessibility")
    expect(block).to_be_in_viewport(ratio=1)
    barrier = gettext("Found a barrier on this site? Tell our team.")
    expect(block).to_contain_text(barrier)
    expect(block.locator("a[href^='mailto:']")).to_be_visible()


def test_pricing_slot_stays_hidden_and_unlinked(
    renewal_page: Page, renewal_base_url: str
) -> None:
    response = goto_settled(
        renewal_page, renewal_base_url + "/pricing/", wait_until="load"
    )
    assert response is not None
    assert response.status == NOT_FOUND
    for path in NAMES:
        goto_settled(renewal_page, renewal_base_url + path, wait_until="load")
        assert renewal_page.locator("a[href*='/pricing']").count() == 0, path


def test_forced_colors_zoom_and_javascript_off_keep_the_content(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    browser_report: dict[str, object],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    scenes: dict[str, BrowserContext] = {
        "forced-colors": browser.new_context(
            viewport=DESKTOP, locale="pt-BR", forced_colors="active"
        ),
        "zoom-200": browser.new_context(
            viewport=ZOOM_200,
            device_scale_factor=2,
            locale="pt-BR",
            reduced_motion="reduce",
        ),
        "no-javascript": browser.new_context(
            viewport=DESKTOP, locale="pt-BR", java_script_enabled=False
        ),
    }
    try:
        for scene, context in scenes.items():
            page = context.new_page()
            goto_settled(page, renewal_base_url + "/", wait_until="load")
            expect(page.locator("h1")).to_be_visible()
            if scene == "forced-colors":
                expect(page.locator(".site-brand-name")).to_be_visible()
            if scene != "no-javascript":
                assert page.evaluate(OVERFLOW_JS) <= 0, scene
            _record(
                browser_report,
                {
                    "assertion": f"home keeps its content: {scene}",
                    "capture": _capture(page, renewal_artifact_root, f"home-{scene}"),
                    "surface": "/",
                },
            )
    finally:
        for context in scenes.values():
            context.close()


# DevTools network and CPU throttling exist only on Chromium, so the budget
# scene is defined on the Chromium leg alone (never an empty or skipped
# parametrization); every other scene runs on every engine.
if selected_engine() == "chromium":

    def test_every_page_meets_the_throttled_lcp_budget(
        renewal_page: Page,
        renewal_base_url: str,
        renewal_artifact_root: Path,
        browser_report: dict[str, object],
    ) -> None:
        browser = renewal_page.context.browser
        assert browser is not None
        measurements = []
        for path in PAGES:
            context = browser.new_context(
                viewport=MOBILE_VIEWPORT, is_mobile=True, has_touch=True
            )
            try:
                page = context.new_page()
                throttle(page)
                measurements.append(measure_page(page, renewal_base_url, path))
            finally:
                context.close()
        report = verdict(measurements)
        destination = _folder(renewal_artifact_root) / "perf-budget.json"
        destination.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        destination.chmod(0o600)
        slow = [(m.path, m.lcp_ms) for m in measurements if not m.within_budget]
        assert slow == [], (LCP_BUDGET_MS, slow)
        _record(
            browser_report,
            {
                "assertion": f"LCP < {LCP_BUDGET_MS:.0f} ms on Slow 4G with 4x CPU",
                "lcp_ms": {m.path: round(m.lcp_ms) for m in measurements},
                "report": "website/perf-budget.json",
                "surface": "perf",
            },
        )
