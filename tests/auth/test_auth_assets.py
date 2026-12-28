from __future__ import annotations

import re
from pathlib import Path

import pytest
from apps.core.views import SHELL_STATIC_ASSETS
from django.contrib.staticfiles import finders

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
TILES = "brand/clinic-ops-tiles.svg"
# The approved drawing, whole: a navy square and four quarter circles.
APPROVED_TILES = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96"'
    ' viewBox="0 0 96 96">'
    '<path d="M0 0h96v96H0z" fill="#0f2d3a"/>'
    '<path d="M0 0h48a48 48 0 0 1-48 48z" fill="#14505f"/>'
    '<path d="M96 48v48H48a48 48 0 0 1 48-48z" fill="#007a87"/>'
    '<path d="M48 0h48v48a48 48 0 0 1-48-48z" fill="#123a49"/>'
    '<path d="M0 96V48a48 48 0 0 1 48 48z" fill="#00b894" fill-opacity=".55"/>'
    "</svg>\n"
)
# The screens a person meets on the way in and out.
SPLIT_SCREENS = (
    "login.html",
    "verify.html",
    "step_up.html",
    "enroll.html",
    "recovery.html",
    "recovery_codes.html",
    "logout.html",
)


def _asset_text(path: str) -> str:
    located = finders.find(path)
    assert isinstance(located, str)
    return Path(located).read_text(encoding="utf-8")


def _pure_lines(stylesheet: str) -> int:
    return sum(bool(line.strip()) for line in stylesheet.splitlines())


def test_linked_stylesheets_are_split_into_reviewable_modules() -> None:
    base = (Path(__file__).resolve().parents[2] / "templates" / "base.html").read_text(
        encoding="utf-8"
    )
    linked = re.findall(r"static 'css/([^']+)'", base)
    assert linked == [
        "clinic-os.css",
        "clinic-os-shell.css",
        "clinic-os-auth.css",
        "clinic-os-settings.css",
        "clinic-os-intake.css",
        "clinic-os-scheduling.css",
        "clinic-os-components.css",
    ]
    # Keep the token and primitive sheet at its existing cap; the navigation
    # sheet is checked by the same cap as every separately linked module.
    assert _pure_lines(_asset_text("css/clinic-os.css")) <= 1200
    for path in linked[1:-1]:
        assert _pure_lines(_asset_text(f"css/{path}")) <= 600
    # Both agenda sheets are loaded by the board, not the offline shell.
    board = (TEMPLATES / "scheduling" / "agenda_grid.html").read_text(encoding="utf-8")
    for asset in ("css/clinic-os-agenda.css", "css/clinic-os-agenda-grid.css"):
        assert f"static '{asset}'" in board
        assert _pure_lines(_asset_text(asset)) <= 600
        assert asset not in SHELL_STATIC_ASSETS
    # Plan item 13: the command palette, section row and patient banner are shell
    # parts, so the component library is linked for workspace pages only
    # (inside the workspace-clinic block), never for authentication screens.
    workspace_block = base.split("{% if workspace.clinic %}", 1)[1].split(
        "{% endif %}", 1
    )[0]
    assert "css/clinic-os-components.css" in workspace_block
    assert base.count("css/clinic-os-components.css") == 1


def test_design_tokens_control_typography_and_tablet_gutters() -> None:
    styles = re.sub(r"\s+", " ", _asset_text("css/clinic-os-auth.css"))
    shell_styles = re.sub(r"\s+", " ", _asset_text("css/clinic-os.css"))

    assert "font-family: var(--font-ui)" in shell_styles
    assert "var(--measure-narrow)" in styles
    assert "h2 {" in shell_styles
    assert "font-weight: var(--weight-heading)" in shell_styles
    assert "@media (min-width: 48rem)" in shell_styles
    assert "padding-inline: var(--space-5)" in shell_styles


def test_styles_include_shrink_wrapping_and_locale_aware_breaking() -> None:
    styles = _asset_text("css/clinic-os-auth.css")
    shell_styles = _asset_text("css/clinic-os.css")

    assert "min-width: 0" in styles
    assert "overflow-wrap: anywhere" in styles
    assert ":lang(ko)" in shell_styles
    assert "word-break: keep-all" in shell_styles
    assert ":lang(ja)" in shell_styles
    assert ":lang(zh)" in shell_styles
    assert ".keep-phrase" in shell_styles
    assert "white-space: nowrap" in shell_styles
    assert "transition: none" in shell_styles


def test_cjk_breaking_allows_japanese_and_chinese_emergency_wraps() -> None:
    shell_styles = re.sub(r"\s+", " ", _asset_text("css/clinic-os.css"))

    assert (
        ":lang(ko) { overflow-wrap: normal; word-break: keep-all; line-break: strict; }"
    ) in shell_styles
    assert (
        ":lang(ja), :lang(zh) { overflow-wrap: anywhere; word-break: normal; "
        "line-break: strict; }"
    ) in shell_styles


def test_showcase_groups_localized_semantic_phrases() -> None:
    showcase = (
        Path(__file__).resolve().parents[2] / "templates" / "identity" / "showcase.html"
    ).read_text(encoding="utf-8")

    for phrase in ("다음 단계로", "確認して", "安全地"):
        assert f'<span class="keep-phrase">{phrase}</span>' in showcase


def test_auth_script_manages_busy_state_and_error_focus() -> None:
    script = _asset_text("js/auth-ui.js")

    for event_name in (
        "htmx:beforeRequest",
        "htmx:afterRequest",
        "htmx:responseError",
        "htmx:afterSwap",
    ):
        assert event_name in script
    assert "aria-busy" in script
    assert 'setAttribute("aria-busy", "true")' in script
    assert 'removeAttribute("aria-busy")' in script
    assert ".disabled" in script
    assert "data-focus-error" in script


def test_every_htmx_auth_form_uses_the_shared_lifecycle() -> None:
    template_root = Path(__file__).resolve().parents[2] / "templates" / "identity"
    expected_forms = {
        "login.html": 1,
        "enroll.html": 2,
        "verify.html": 1,
        "logout.html": 1,
    }

    for template_name, expected_count in expected_forms.items():
        source = (template_root / template_name).read_text(encoding="utf-8")
        assert source.count("data-auth-form") == expected_count


@pytest.mark.parametrize("name", [*SPLIT_SCREENS, "protected.html"])
def test_every_form_names_the_address_it_posts_to(name: str) -> None:
    source = (TEMPLATES / "identity" / name).read_text(encoding="utf-8")

    # A form without one posts to the page's own address, with the "#field" of a link
    # that was followed: the browser then goes to that field, not to the message.
    for form in re.findall(r"<form\b[^>]*>", source):
        assert re.search(r""" method="post" action="{% url '[^']+'[^%"]* %}\"""", form)


@pytest.mark.parametrize("name", SPLIT_SCREENS)
def test_the_way_in_and_out_shares_one_layout(name: str) -> None:
    source = (TEMPLATES / "identity" / name).read_text(encoding="utf-8")
    motto = '<p class="auth-motto">{% trans "More time for what matters." %}</p>'

    assert source.count('<section class="auth-shell auth-shell--split"') == 1
    # The motto comes last, so nobody has to listen to it before the form.
    assert source.count(motto) == 1
    assert source.split(motto, 1)[1].split() == ["</section>", "{%", "endblock", "%}"]


def test_the_tiles_are_the_approved_drawing_and_only_a_stylesheet_asks_for_them() -> (
    None
):
    assert _asset_text(TILES) == APPROVED_TILES
    # Decoration: no page names the file, so none preloads it or reads it out, and
    # the service worker does not spend its install on it.
    assert "clinic-ops-tiles" in _asset_text("css/clinic-os-auth.css")
    assert [
        path.name
        for path in TEMPLATES.rglob("*.html")
        if "clinic-ops-tiles" in path.read_text(encoding="utf-8")
    ] == []
    assert TILES not in SHELL_STATIC_ASSETS


def test_each_auth_route_defines_a_meta_description() -> None:
    template_root = Path(__file__).resolve().parents[2] / "templates" / "identity"
    for template_name in (
        "login.html",
        "enroll.html",
        "verify.html",
        "logout.html",
        "protected.html",
        "showcase.html",
    ):
        source = (template_root / template_name).read_text(encoding="utf-8")
        assert "{% block meta_description %}" in source
