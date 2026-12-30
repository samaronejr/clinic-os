"""Design tokens: parse the token blocks of clinic-os.css and prove the pairs.

Raw values live only in ``:root``, ``[data-theme="dark"]`` and
``[data-density="compact"]``. Every text pair must reach 4.5:1 and every
control boundary, focus ring and data-viz hue 3:1, in light and dark. The six
data-viz hues must stay distinguishable under simulated protanopia,
deuteranopia and tritanopia (Machado et al. 2009, severity 1.0).
"""

from __future__ import annotations

import hashlib
import itertools
import math
import re
from pathlib import Path
from typing import Final

import pytest
import yaml
from apps.core.views import SHELL_STATIC_ASSETS
from django.contrib.staticfiles import finders

ROOT: Final = Path(__file__).resolve().parents[2]
CSS: Final = ROOT / "static" / "css"
SHELL_CSS: Final = CSS / "clinic-os.css"
COMPONENT_CSS: Final = CSS / "clinic-os-components.css"
RECEPTION_CSS: Final = CSS / "clinic-os-reception.css"
INBOX_CSS: Final = CSS / "clinic-os-inbox.css"
MESSAGES_CSS: Final = CSS / "clinic-os-messages.css"
WEBSITE_CSS: Final = CSS / "clinic-os-website.css"
PORTAL_CONTRAST_CSS: Final = CSS / "clinic-os-portal-contrast.css"
AXE: Final = ROOT / "static" / "vendor" / "axe"
AXE_SHA256: Final = "c24f097bd2f451d4f933e8bc7d8d539f8672a2ebcb5cc9f9f3eec8ca9470a0c1"
AXE_LICENSE_SHA256: Final = (
    "af175b9d96ee93c21a036152e1b905b0b95304d4ae8c2c921c7609100ba8df7e"
)
PLEX: Final = ROOT / "static" / "vendor" / "ibm-plex-sans"
PLEX_FACES: Final = {
    "400": "IBMPlexSans-Regular-Latin1.woff2",
    "600": "IBMPlexSans-SemiBold-Latin1.woff2",
}
PLEX_SHA256: Final = {
    "IBMPlexSans-Regular-Latin1.woff2": (
        "bdb53f2af84b15e0a742428f5e199dacc3e6fd60776f0aebd9f700e2c97c960f"
    ),
    "IBMPlexSans-SemiBold-Latin1.woff2": (
        "8251b7fc61b580c2f52550fa69b3c49fb94fc333815ad301ca6b1f6d15420f85"
    ),
    "LICENSE.txt": "7e6b2818edbd8f6a01ae80641cc8f16a51080d08fb4e532be3a0b6f74adb07da",
}
# The range upstream declares for these files: exactly the characters they hold.
PLEX_RANGE: Final = (
    "U+0020-007E, U+00A0-00FF, U+0131, U+0152-0153, U+02C6, U+02DA, U+02DC,"
    " U+2013-2014, U+2018-201A, U+201C-201E, U+2020-2022, U+2026, U+2030,"
    " U+2039-203A, U+2044, U+20AC, U+2122, U+2212, U+FB01-FB02"
)
# DESIGN.md type role -> its size, weight and line-height tokens. No weight
# token means regular, 400.
TYPE_ROLES: Final[dict[str, tuple[str, str | None, str | None]]] = {
    "display": ("--text-display", "--weight-title", "--leading-title"),
    "title": ("--text-title", "--weight-title", "--leading-title"),
    "heading": ("--text-heading", "--weight-heading", "--leading-heading"),
    "lede": ("--text-lede", None, "--leading-body"),
    "body": ("--text-body", None, "--leading-body"),
    "small": ("--text-small", None, "--leading-small"),
    "label": ("--text-small", "--weight-label", "--leading-label"),
    "meta": ("--text-meta", None, "--leading-small"),
    "micro": ("--text-micro", None, None),
}
RADII: Final = {
    "control": "--radius-1",
    "surface": "--radius-2",
    "pill": "--radius-pill",
}
TEXT: Final = 4.5
UI: Final = 3.0
CVD_MIN_DELTA_E: Final = 12.0
NORMAL_MIN_DELTA_E: Final = 20.0
BLOCKS: Final = {
    "root": ":root",
    "dark": '[data-theme="dark"]',
    "compact": '[data-density="compact"]',
}
RAW_COLOR: Final = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(|\boklch\(")

# (foreground, background, minimum, role) - text pairs need 4.5:1, UI 3:1.
PAIRS: Final = (
    ("--color-ink", "--color-surface", TEXT, "body text on canvas"),
    ("--color-ink", "--color-surface-raised", TEXT, "text on panels"),
    ("--color-ink", "--color-surface-sunken", TEXT, "text on sunken paper"),
    ("--color-ink", "--color-selection", TEXT, "text on selected rows"),
    ("--color-ink-soft", "--color-surface", TEXT, "hints on canvas"),
    ("--color-ink-soft", "--color-surface-raised", TEXT, "hints on panels"),
    ("--color-ink-soft", "--color-surface-sunken", TEXT, "disabled text"),
    ("--color-ink-soft", "--color-selection", TEXT, "quiet state on selected rows"),
    ("--color-primary", "--color-surface", TEXT, "links on canvas"),
    ("--color-primary", "--color-surface-raised", TEXT, "links on panels"),
    ("--color-primary-strong", "--color-surface-raised", TEXT, "secondary action"),
    ("--color-primary-strong", "--color-selection", TEXT, "action on selection"),
    ("--color-on-primary", "--color-primary", TEXT, "primary button"),
    ("--color-on-primary", "--color-primary-strong", TEXT, "primary hover"),
    ("--color-success", "--color-success-tint", TEXT, "success notice"),
    ("--color-success", "--color-surface-raised", TEXT, "success text"),
    ("--color-error", "--color-error-tint", TEXT, "error notice"),
    ("--color-error", "--color-surface-raised", TEXT, "error text"),
    ("--color-warning", "--color-warning-tint", TEXT, "warning notice"),
    ("--color-warning", "--color-surface-raised", TEXT, "warning text"),
    ("--color-info", "--color-info-tint", TEXT, "info notice"),
    ("--color-info", "--color-surface-raised", TEXT, "info text"),
    ("--color-primary-strong", "--color-warning-tint", TEXT, "action in warning"),
    ("--color-primary-strong", "--color-error-tint", TEXT, "action in error"),
    ("--color-ink-on-dark", "--color-surface-dark", TEXT, "nav current"),
    ("--color-ink-on-dark-soft", "--color-surface-dark", TEXT, "nav items"),
    ("--color-ink-on-dark-muted", "--color-surface-dark", TEXT, "nav unavailable"),
    ("--color-ink-on-dark", "--color-surface-dark-hover", TEXT, "nav hover"),
    ("--color-on-marker", "--color-success-marker", TEXT, "nav success badge"),
    ("--color-control-border", "--color-surface-raised", UI, "control boundary"),
    ("--color-control-border", "--color-surface", UI, "control on canvas"),
    ("--color-focus", "--color-surface", UI, "focus ring on canvas"),
    ("--color-focus", "--color-surface-raised", UI, "focus ring on panels"),
    ("--color-focus", "--color-selection", UI, "focus ring on selection"),
    ("--color-focus-on-dark", "--color-surface-dark", UI, "focus ring on nav"),
    ("--color-marker", "--color-surface-dark", UI, "current-item bar"),
    ("--color-primary", "--color-surface-raised", UI, "loading border"),
    ("--color-error", "--color-surface-raised", UI, "invalid border"),
    ("--color-warning", "--color-surface-raised", UI, "stale border"),
)
DARK_UNCHANGED: Final = frozenset(
    {"--color-ink-on-dark", "--color-ink-on-dark-soft", "--color-ink-on-dark-muted"}
)
VIZ_SURFACES: Final = ("--color-surface", "--color-surface-raised")
# Every selector that takes the overlay shadow: only what floats over the page.
OVERLAY_SURFACES: Final = frozenset(
    {
        ".combobox-listbox",
        ".command-palette",
        ".dialog",
        ".drawer--docked",
        ".has-rail .nav-list",
        ".nav-more-list",
        ".nav-switch-list",
        ".patient-banner:not(.patient-banner--specimen)",
        ".scribe-decision",
        ".toast",
    }
)
CVD: Final[dict[str, tuple[tuple[float, float, float], ...]]] = {
    "protan": (
        (0.152286, 1.052583, -0.204868),
        (0.114503, 0.786281, 0.099216),
        (-0.003882, -0.048116, 1.051998),
    ),
    "deutan": (
        (0.367322, 0.860646, -0.227968),
        (0.280085, 0.672501, 0.047413),
        (-0.011820, 0.042940, 0.968881),
    ),
    "tritan": (
        (1.255528, -0.076749, -0.178779),
        (-0.078411, 0.930809, 0.147602),
        (0.004733, 0.691367, 0.303900),
    ),
}


def _strip_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)


def _block(css: str, selector: str) -> dict[str, str]:
    match = re.search(re.escape(selector) + r"\s*\{(.*?)\n\}", css, flags=re.DOTALL)
    assert match is not None, selector
    declarations = re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", match.group(1))
    return {name: " ".join(value.split()) for name, value in declarations}


def _tokens() -> dict[str, dict[str, str]]:
    css = _strip_comments(SHELL_CSS.read_text(encoding="utf-8"))
    return {name: _block(css, selector) for name, selector in BLOCKS.items()}


def _theme(theme: str) -> dict[str, str]:
    tokens = _tokens()
    merged = dict(tokens["root"])
    if theme == "dark":
        merged.update(tokens["dark"])
    return merged


def _resolve(tokens: dict[str, str], name: str, depth: int = 0) -> str:
    assert depth < 10, name
    value = tokens[name]
    match = re.fullmatch(r"var\((--[a-z0-9-]+)\)", value)
    return _resolve(tokens, match.group(1), depth + 1) if match else value


def _rgb(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"#([0-9a-f]{6})", value.lower())
    assert match is not None, value
    raw = match.group(1)
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


def _linear(channel: float) -> float:
    channel /= 255
    return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4


def _luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = (_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(first: str, second: str) -> float:
    """WCAG 2.x contrast ratio of two #rrggbb colors."""
    a, b = _luminance(_rgb(first)), _luminance(_rgb(second))
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


type Vector = tuple[float, float, float]
type Matrix = tuple[tuple[float, float, float], ...]


def _lab(linear: Vector) -> Vector:
    r, g, b = linear
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    return (116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z)))


def _simulate(hex_color: str, matrix: Matrix | None) -> Vector:
    r, g, b = (_linear(c) for c in _rgb(hex_color))
    if matrix is None:
        return _lab((r, g, b))

    def row(weights: tuple[float, float, float]) -> float:
        return max(0.0, min(1.0, weights[0] * r + weights[1] * g + weights[2] * b))

    return _lab((row(matrix[0]), row(matrix[1]), row(matrix[2])))


def _delta_e(a: Vector, b: Vector) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))


def contrast_rows(theme: str) -> list[tuple[str, str, str, str, str, float, float]]:
    """Resolved (role, fg, bg, fg hex, bg hex, ratio, minimum) rows for evidence."""
    tokens = _theme(theme)
    rows = []
    for fg, bg, minimum, role in PAIRS:
        fg_value, bg_value = _resolve(tokens, fg), _resolve(tokens, bg)
        rows.append(
            (
                role,
                fg,
                bg,
                fg_value,
                bg_value,
                contrast(fg_value, bg_value),
                minimum,
            )
        )
    for index in range(1, 7):
        for surface in VIZ_SURFACES:
            fg_value = _resolve(tokens, f"--viz-{index}")
            bg_value = _resolve(tokens, surface)
            rows.append(
                (
                    f"data-viz {index}",
                    f"--viz-{index}",
                    surface,
                    fg_value,
                    bg_value,
                    contrast(fg_value, bg_value),
                    UI,
                )
            )
    return rows


def test_token_blocks_exist_and_dark_overrides_every_semantic_color() -> None:
    tokens = _tokens()
    light_colors = {
        name
        for name, value in tokens["root"].items()
        if name.startswith(("--color-", "--viz-")) and RAW_COLOR.search(value)
    }
    # Every color that is a raw value in light is re-decided for dark, except
    # the navigation ink, which sits on the navigation band in both themes.
    assert light_colors - DARK_UNCHANGED == light_colors & set(tokens["dark"]), sorted(
        light_colors - DARK_UNCHANGED - set(tokens["dark"])
    )
    assert {f"--viz-{n}" for n in range(1, 7)} <= set(tokens["dark"])
    # A navy shadow cannot lift a surface off a navy canvas, so dark decides
    # the one overlay shadow again.
    assert "--shadow-overlay" in set(tokens["root"]) & set(tokens["dark"])
    assert set(tokens["compact"]) == {
        "--density-stack",
        "--density-cell-block",
        "--density-cell-inline",
        "--density-panel-pad",
        "--density-notice-block",
        "--density-gap",
    }
    assert {name for name in tokens["root"] if name.startswith("--density-")} >= set(
        tokens["compact"]
    )
    # Density never shrinks targets: compact leaves --control-height alone.
    assert "--control-height" not in tokens["compact"]
    assert "--density-row-min" not in tokens["compact"]
    assert tokens["root"]["--duration-2"] == "160ms"
    assert tokens["root"]["--duration-3"] == "240ms"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_token_pair_meets_its_contrast_floor(theme: str) -> None:
    failures = [row for row in contrast_rows(theme) if row[5] < row[6]]
    assert failures == []


def test_portal_higher_contrast_draws_lines_at_the_text_floor() -> None:
    sheet = _strip_comments(PORTAL_CONTRAST_CSS.read_text(encoding="utf-8"))
    default = _theme("light")
    chosen = default | _block(sheet, ":root")
    for line in ("--color-line", "--color-control-border"):
        for surface in ("--color-surface", "--color-surface-raised"):
            ratio = contrast(_resolve(chosen, line), _resolve(default, surface))
            assert ratio >= TEXT, (line, surface, round(ratio, 2))


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_data_viz_hues_stay_distinct_under_color_vision_deficiency(theme: str) -> None:
    tokens = _theme(theme)
    hues = [_resolve(tokens, f"--viz-{n}") for n in range(1, 7)]
    assert len(set(hues)) == len(hues)
    normal = [_simulate(hue, None) for hue in hues]
    assert (
        min(_delta_e(a, b) for a, b in itertools.combinations(normal, 2))
        >= NORMAL_MIN_DELTA_E
    )
    for kind, matrix in CVD.items():
        simulated = [_simulate(hue, matrix) for hue in hues]
        worst = min(_delta_e(a, b) for a, b in itertools.combinations(simulated, 2))
        assert worst >= CVD_MIN_DELTA_E, (theme, kind, round(worst, 1))


def test_raw_values_live_only_in_the_token_blocks() -> None:
    for path in CSS.glob("*.css"):
        css = _strip_comments(path.read_text(encoding="utf-8"))
        if path == SHELL_CSS:
            for selector in BLOCKS.values():
                css = re.sub(
                    re.escape(selector) + r"\s*\{.*?\n\}",
                    "",
                    css,
                    count=1,
                    flags=re.DOTALL,
                )
        assert RAW_COLOR.findall(css) == [], path.name

    messages = _strip_comments(MESSAGES_CSS.read_text(encoding="utf-8"))
    assert "var(--rule" not in messages
    assert "var(--paper" not in messages


def test_component_styles_keep_work_surfaces_flat() -> None:
    components = _strip_comments(COMPONENT_CSS.read_text(encoding="utf-8"))
    reception = _strip_comments(RECEPTION_CSS.read_text(encoding="utf-8"))
    inbox = _strip_comments(INBOX_CSS.read_text(encoding="utf-8"))
    website = _strip_comments(WEBSITE_CSS.read_text(encoding="utf-8"))
    for banned in (
        "gradient(",
        "backdrop-filter",
        "filter: blur",
        "text-shadow",
        "@keyframes",
        "animation:",
        "@import",
        "font-face",
    ):
        assert banned not in components, banned
        assert banned not in reception, f"{RECEPTION_CSS.name}: {banned}"
        assert banned not in inbox, f"{INBOX_CSS.name}: {banned}"
        assert banned not in website, f"{WEBSITE_CSS.name}: {banned}"
    # Work surfaces stay flat; what floats takes the one overlay shadow.
    for path, css in (
        (COMPONENT_CSS, components),
        (RECEPTION_CSS, reception),
        (INBOX_CSS, inbox),
        (WEBSITE_CSS, website),
    ):
        for value in re.findall(r"box-shadow\s*:\s*([^;}]+)", css, re.IGNORECASE):
            assert value.strip() in {"var(--shadow-overlay)", "none"}, (
                path.name,
                value,
            )
    # Every transition goes through the motion tokens and reduced motion
    # removes the reveal transitions.
    for value in re.findall(r"transition:\s*([^;]+);", components + inbox + website):
        assert value.strip() in {
            "var(--transition-state)",
            "var(--transition-reveal)",
            "none",
        }, value
    assert "@media (prefers-reduced-motion: reduce)" in components
    assert "@media (forced-colors: active)" in components


def test_only_the_listed_surfaces_take_the_overlay_shadow() -> None:
    users = {
        " ".join(selector.split())
        for path in CSS.glob("*.css")
        for selectors, body in re.findall(
            r"([^{}]+)\{([^{}]*)\}", _strip_comments(path.read_text(encoding="utf-8"))
        )
        if re.search(r"var\(\s*--shadow-overlay\b", body, re.IGNORECASE)
        for selector in selectors.split(",")
    }
    assert users == OVERLAY_SURFACES


def test_design_md_documents_exactly_the_implemented_raw_colors() -> None:
    design = (ROOT / "DESIGN.md").read_text(encoding="utf-8")
    frontmatter = design.split("---", 2)[1]
    colors = frontmatter.split("colors:", 1)[1].split("typography:", 1)[0]
    documented = {value.lower() for value in re.findall(r'"(#[0-9a-fA-F]{6})"', colors)}
    tokens = _tokens()
    implemented = {
        value.lower()
        for block in tokens.values()
        for value in block.values()
        if re.fullmatch(r"#[0-9a-fA-F]{6}", value)
    }
    assert documented == implemented, (
        sorted(documented - implemented),
        sorted(implemented - documented),
    )


def test_design_md_documents_the_implemented_type_and_radii() -> None:
    design = (ROOT / "DESIGN.md").read_text(encoding="utf-8")
    documented = yaml.safe_load(design.split("---", 2)[1])
    root = _tokens()["root"]
    rail = _block(_strip_comments(SHELL_CSS.read_text(encoding="utf-8")), ".has-rail")
    typography = dict(documented["typography"])
    # The rail changes the size of body text and nothing else.
    body_rail = {**typography["body"], "fontSize": rail["--text-body"]}
    assert typography.pop("body-rail") == body_rail
    assert set(typography) == set(TYPE_ROLES)
    for role, (size, weight, leading) in TYPE_ROLES.items():
        style = typography[role]
        assert style["fontFamily"] == root["--font-ui"].replace('"', ""), role
        assert style["fontSize"] == root[size], role
        assert str(style["fontWeight"]) == (root[weight] if weight else "400"), role
        if leading is not None:
            assert str(style["lineHeight"]) == root[leading], role
    assert documented["rounded"] == {name: root[token] for name, token in RADII.items()}
    # A new size or radius needs its line in DESIGN.md.
    for prefix, tokens in (
        ("--text-", {size for size, _, _ in TYPE_ROLES.values()}),
        ("--radius-", set(RADII.values())),
    ):
        assert {name for name in root if name.startswith(prefix)} == tokens


def test_ui_font_is_vendored_unmodified_and_never_precached() -> None:
    shipped = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in PLEX.glob("*")
    }
    assert shipped == PLEX_SHA256
    assert not any("ibm-plex" in asset for asset in SHELL_STATIC_ASSETS)


def test_font_faces_live_in_one_sheet_and_every_document_preloads_them() -> None:
    declared = {}
    for path in CSS.glob("*.css"):
        css = _strip_comments(path.read_text(encoding="utf-8"))
        faces = re.findall(r"@font-face\s*\{(.*?)\}", css, flags=re.DOTALL)
        if faces:
            declared[path.name] = [
                dict(re.findall(r"([a-z-]+)\s*: ([^;]+);", " ".join(face.split())))
                for face in faces
            ]
    assert declared == {
        SHELL_CSS.name: [
            {
                "font-family": '"IBM Plex Sans"',
                "font-style": "normal",
                "font-weight": weight,
                "font-display": "swap",
                "src": f'url("../vendor/ibm-plex-sans/{name}") format("woff2")',
                "unicode-range": PLEX_RANGE,
            }
            for weight, name in PLEX_FACES.items()
        ]
    }
    # Without crossorigin the preload does not match the font request, and the
    # browser downloads each file twice.
    documents = [
        path
        for path in (ROOT / "templates").rglob("*.html")
        if "static 'css/clinic-os.css'" in path.read_text(encoding="utf-8")
    ]
    assert documents
    for path in documents:
        for name in PLEX_FACES.values():
            assert (
                '<link rel="preload" href="{% static '
                f"'vendor/ibm-plex-sans/{name}'"
                ' %}" as="font" type="font/woff2" crossorigin>'
            ) in path.read_text(encoding="utf-8"), (path.name, name)


def test_styles_ask_only_for_the_two_shipped_weights() -> None:
    # A browser fakes any other weight, or picks the nearest file without saying so.
    root = _tokens()["root"]
    tokens = {name for name in root if name.startswith("--weight-")}
    allowed = {*PLEX_FACES, *(f"var({name})" for name in tokens)}
    keywords = {"normal": "400", "bold": "700"}
    for path in CSS.glob("*.css"):
        css = _strip_comments(path.read_text(encoding="utf-8"))
        # A sheet may not give a weight token another value either.
        for value in re.findall(r"--weight-[\w-]+\s*:\s*([^;}]+)", css):
            assert value.strip() in PLEX_FACES, (path.name, value)
        for value in re.findall(r"font-weight\s*:\s*([^;}]+)", css):
            weight = value.strip()
            assert keywords.get(weight, weight) in allowed, (path.name, weight)
        # The shorthand could bring in a family and a weight of its own.
        for value in re.findall(r"(?<![\w-])font\s*:\s*([^;}]+)", css):
            assert value.strip() == "inherit", (path.name, value)


def test_long_words_and_options_cannot_widen_the_page_in_webkit() -> None:
    # Only WebKit needs these two rules, so the other engines would not miss them.
    css = _strip_comments(SHELL_CSS.read_text(encoding="utf-8"))
    rules = [
        ({name.strip() for name in selectors.split(",")}, body)
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    ]
    typed = {"dd", "pre", ".consent-text", ".portal-thread-body", ".review-text"}
    assert any(
        {*typed, ".thread__body"} <= names and "text-rendering: optimizeSpeed" in body
        for names, body in rules
    )
    assert any(
        names == {"select"} and "contain: paint" in body for names, body in rules
    )


def test_axe_is_vendored_licensed_pinned_and_never_precached() -> None:
    script = AXE / "axe.min.js"
    assert hashlib.sha256(script.read_bytes()).hexdigest() == AXE_SHA256
    license_bytes = (AXE / "LICENSE").read_bytes()
    assert hashlib.sha256(license_bytes).hexdigest() == AXE_LICENSE_SHA256
    assert license_bytes.startswith(b"Mozilla Public License, version 2.0")
    assert (AXE / "LICENSE-3RD-PARTY.txt").is_file()
    assert not any(asset.startswith("vendor/axe") for asset in SHELL_STATIC_ASSETS)
    worker = (ROOT / "templates" / "clinic-os-sw.js").read_text(encoding="utf-8")
    assert "axe" not in worker
    for template in (ROOT / "templates").rglob("*.html"):
        assert "vendor/axe" not in template.read_text(encoding="utf-8"), template


TEMPLATES: Final = ROOT / "templates"
TILES: Final = "brand/clinic-ops-tiles.svg"
# The approved drawing, whole: a navy square and four quarter circles.
APPROVED_TILES: Final = (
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
SPLIT_SCREENS: Final = (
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


def test_board_stylesheets_are_not_precached() -> None:
    # Both agenda sheets are loaded by the board, not the offline shell.
    board = (TEMPLATES / "scheduling" / "agenda_grid.html").read_text(encoding="utf-8")
    for asset in ("css/clinic-os-agenda.css", "css/clinic-os-agenda-grid.css"):
        assert f"static '{asset}'" in board
        assert _pure_lines(_asset_text(asset)) <= 600
        assert asset not in SHELL_STATIC_ASSETS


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
