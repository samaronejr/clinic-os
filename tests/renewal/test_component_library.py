"""Component library contracts that do not need a browser.

Chart geometry, the SC-8 state vocabulary, the showcase matrix, and the
static rules for component scripts (strict plain scripts, no storage).
"""

from __future__ import annotations

import itertools
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Final

import pytest
from apps.core.charts import (
    MARKERS,
    NARROW,
    WIDE,
    ChartDataError,
    ChartFrame,
    display_number,
    marker_path,
    trend_geometry,
)
from apps.core.templatetags.components import (
    COMPONENT_STATES,
    PRIMITIVE_EXTRA_STATES,
    diff_counts,
)
from apps.identity.showcase_data import DIFF_LINES, showcase_fixture
from apps.identity.templatetags.clinic_locale import appointment_label
from apps.scheduling.models import Appointment
from django.template.loader import render_to_string
from django.utils.translation import gettext, pgettext

ROOT: Final = Path(__file__).resolve().parents[2]
COMPONENT_JS: Final = ROOT / "static" / "js" / "components"
SC8_STATES: Final = (
    "default",
    "hover",
    "focus",
    "active",
    "disabled",
    "loading",
    "error",
    "success",
    "empty",
    "stale",
    "conflict",
    "permission-denied",
    "offline",
)
COMPONENTS: Final = (
    "dialog",
    "drawer",
    "combobox",
    "datetime",
    "resource_grid",
    "command_palette",
    "patient_banner",
    "toast",
    "tabs",
    "segmented",
    "editor",
    "provenance",
    "citation",
    "diff",
    "document_viewer",
    "chart",
)
PRIMITIVES: Final = ("navigation", "field", "action", "status", "table", "panel")
SPEC: Final = re.compile(r'data-primitive="([a-z_]+)" data-state="([a-z-]+)"')
# DESIGN.md, Visit scale: the tone and the glyph of each stored status.
VISIT_SCALE: Final = {
    "requested": ("pending", "clock"),
    "held": ("pending", "clock"),
    "scheduled": ("neutral", "agenda"),
    "arrived": ("waiting", "clock"),
    "in_progress": ("active", "user"),
    "completed": ("done", "check"),
    "no_show": ("missed", "close"),
    "cancelled": ("off", "close"),
    "expired": ("neutral", "close"),
}
VISIT_STATE: Final = re.compile(
    r'<span class="badge visit-state visit-state--([a-z]+)"'
    r' data-visit-state="([a-z_]+)">(<svg.*?</svg>)\s*([^<]+)</span>\s*',
    re.DOTALL,
)


class RenderedIconParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, dict(attrs)))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)


def test_state_vocabulary_is_exactly_sc8_in_order() -> None:
    assert tuple(state.key for state in COMPONENT_STATES) == SC8_STATES
    assert {state.key for state in PRIMITIVE_EXTRA_STATES} == {
        "hover",
        "active",
        "empty",
        "stale",
        "conflict",
        "permission-denied",
        "offline",
    }
    for state in COMPONENT_STATES:
        assert str(state.label) == gettext(str(state.label))


def test_showcase_renders_every_component_and_primitive_in_every_state() -> None:
    html = render_to_string("identity/showcase.html")
    pairs = SPEC.findall(html)
    assert len(pairs) == len(set(pairs)), "duplicate specimen"
    expected = {
        (name, state) for name in (*COMPONENTS, *PRIMITIVES) for state in SC8_STATES
    }
    assert set(pairs) == expected
    # Every specimen renders the component itself, not only its heading.
    for chunk in html.split('<article class="spec" data-primitive=')[1:]:
        body = chunk.split("</article>", 1)[0]
        after_heading = body.split("</h3>", 1)[1]
        assert "<" in after_heading.strip(), chunk[:60]
    ids = re.findall(r'\sid="([^"]+)"', html)
    duplicates = sorted({value for value in ids if ids.count(value) > 1})
    assert duplicates == []
    assert "otpauth://" not in html
    assert "vendor/axe" not in html
    for script in sorted(COMPONENT_JS.glob("*.js")):
        assert f"js/components/{script.name}" in html, script.name


def test_literal_icon_includes_reference_drawn_decorative_glyphs() -> None:
    icon_template = (ROOT / "templates/includes/components/icon.html").read_text(
        encoding="utf-8"
    )
    drawn_names = re.findall(r'name == "([^"]+)"', icon_template)
    include_names = {
        name
        for path in (ROOT / "templates").rglob("*.html")
        for name in re.findall(
            r'icon\.html" with name="([^"]+)"', path.read_text(encoding="utf-8")
        )
    }

    assert include_names, "no literal icon includes found in templates"
    assert drawn_names, "no drawn icon names found in icon.html"
    drawn_name_set = set(drawn_names)
    assert len(drawn_names) == len(drawn_name_set), "duplicate drawn icon name"
    for name in sorted(include_names):
        assert name in drawn_name_set, f"icon include names undrawn glyph {name!r}"

    gallery = (
        render_to_string("identity/showcase.html")
        .split('<section class="spec-section" id="icons">', 1)[1]
        .split("</section>", 1)[0]
    )
    specimens = re.findall(r'<article class="spec"><h3>([^<]+)</h3>', gallery)
    assert specimens == drawn_names

    for name in drawn_names:
        html = render_to_string("includes/components/icon.html", {"name": name})
        parser = RenderedIconParser()
        parser.feed(html)
        parser.close()
        assert parser.elements, name
        root, attributes = parser.elements[0]
        assert root == "svg", name
        assert attributes.get("class") == "icon", name
        assert attributes.get("aria-hidden") == "true", name
        has_shape = any(
            tag in {"circle", "ellipse", "line", "path", "polygon", "polyline", "rect"}
            for tag, _ in parser.elements[1:]
        )
        assert has_shape, name


def test_icons_have_a_size_on_pages_without_the_component_sheet() -> None:
    # Field errors draw one on sign-up and recovery, which load only these two.
    css = {
        name: (ROOT / "static" / "css" / name).read_text(encoding="utf-8")
        for name in ("clinic-os.css", "clinic-os-components.css")
    }
    rule = re.search(
        r"^\.icon \{(.*?)^\}", css["clinic-os.css"], re.DOTALL | re.MULTILINE
    )
    assert rule is not None
    assert "width: var(--icon-size)" in rule.group(1)
    assert (
        re.search(r"^\.icon \{", css["clinic-os-components.css"], re.MULTILINE) is None
    )


def test_each_standard_state_has_its_own_title_and_glyph() -> None:
    def shown(**context: str) -> tuple[str, str]:
        html = render_to_string("includes/components/state.html", context)
        title = re.search(r'<strong class="state-note-title">([^<]+)</strong>', html)
        glyph = re.search(r"<svg.*?</svg>", html, re.DOTALL)
        assert title is not None
        assert glyph is not None
        return title.group(1), glyph.group(0)

    states = ("empty", "loading", "permission-denied", "offline")
    titles, glyphs = zip(*(shown(state=state) for state in states), strict=True)
    assert len(set(titles)) == len(states), titles
    assert len(set(glyphs)) == len(states), glyphs
    # A page that names its own state keeps the state's glyph.
    assert shown(state="empty", title="Nenhum paciente") == (
        "Nenhum paciente",
        glyphs[0],
    )


def _visit_state(status: str, *, late: bool = False) -> tuple[str, str, str]:
    """Render the include and return its word, tone and glyph."""
    html = render_to_string(
        "includes/components/visit_state.html", {"status": status, "late": late}
    )
    shown = VISIT_STATE.fullmatch(html)
    assert shown is not None, html
    tone, stored, glyph, word = shown.groups()
    assert stored == status
    return word, tone, glyph


def _glyph(name: str) -> str:
    return render_to_string("includes/components/icon.html", {"name": name}).strip()


def test_every_visit_state_has_one_word_one_tone_and_one_glyph() -> None:
    icon = (ROOT / "templates/includes/components/icon.html").read_text("utf-8")
    css = (ROOT / "static/css/clinic-os-components.css").read_text("utf-8")
    assert set(VISIT_SCALE) == set(Appointment.Status.values)
    words = {pgettext("visit state", "Late")}
    for status, (tone, glyph) in VISIT_SCALE.items():
        assert f'name == "{glyph}"' in icon, glyph
        assert re.search(rf"^\.visit-state--{tone}\b", css, re.MULTILINE), tone
        shown = (appointment_label(status), tone, _glyph(glyph))
        assert _visit_state(status) == shown
        words.add(shown[0])
    # Words tell the states apart on their own: tones and glyphs repeat.
    assert len(words) == len(VISIT_SCALE) + 1


def test_only_a_scheduled_visit_can_read_late() -> None:
    late = (pgettext("visit state", "Late"), "missed", _glyph("clock"))
    assert _visit_state("scheduled", late=True) == late
    for status in set(VISIT_SCALE) - {"scheduled"}:
        assert _visit_state(status, late=True) == _visit_state(status)


# "duplicate" has a label, but it is a reason for cancelling and not a state.
@pytest.mark.parametrize("status", ["teleported", "late", "duplicate", ""])
def test_an_unknown_visit_state_is_refused(status: str) -> None:
    with pytest.raises(KeyError):
        _visit_state(status)


def test_component_scripts_are_strict_plain_and_storage_free() -> None:
    scripts = sorted(COMPONENT_JS.glob("*.js"))
    assert {path.stem for path in scripts} == {
        "announcer",
        "combobox",
        "command-palette",
        "datetime",
        "dialog",
        "document-viewer",
        "drawer",
        "editor-shell",
        "resource-grid",
        "tabs",
    }
    for path in scripts:
        source = path.read_text(encoding="utf-8")
        assert '"use strict";' in source, path.name
        for banned in (
            "localStorage",
            "sessionStorage",
            "indexedDB",
            "caches.",
            "history.pushState",
            "import ",
            "export ",
            "eval(",
            "new Function",
        ):
            assert banned not in source, (path.name, banned)


def test_trend_geometry_scales_values_marks_range_and_builds_the_table() -> None:
    geometry = trend_geometry(
        [
            {"name": "Hb", "values": ["11.4", "12.1", None, "16.5"]},
            {"name": "Ht", "values": ["35", "36", "37", "38"]},
        ],
        labels=["01", "02", "03", "04"],
        ref_low="12",
        ref_high="16",
    )
    first, second = geometry.series
    assert (first.index, first.marker, second.marker) == (1, MARKERS[0], MARKERS[1])
    assert len(first.points) == 3
    assert [point.out_of_range for point in first.points] == [True, False, True]
    assert geometry.out_of_range_count == 2 + 4
    ys = [point.y for point in second.points]
    assert ys == sorted(ys, reverse=True)
    assert geometry.plot_left <= first.points[0].x < first.points[-1].x
    assert geometry.reference is not None
    assert geometry.reference.label == "12-16"
    assert geometry.rows[2].values == ("", "37")
    assert geometry.rows[0].values == ("11,4", "35")
    labels = [Decimal(tick.label.replace(",", ".")) for tick in geometry.ticks]
    steps = {b - a for a, b in itertools.pairwise(labels)}
    assert len(steps) == 1
    assert labels[0] <= Decimal("11.4")
    assert labels[-1] >= Decimal(38)


def test_single_point_and_one_sided_ranges_still_draw() -> None:
    geometry = trend_geometry(
        [{"name": "PA", "values": ["120"]}], labels=["hoje"], ref_high="130"
    )
    assert (
        geometry.series[0].points[0].x == (geometry.plot_left + geometry.plot_right) / 2
    )
    assert geometry.reference is not None
    assert geometry.reference.label == "130"
    flat = trend_geometry([{"name": "x", "values": ["0", "0"]}], labels=["a", "b"])
    assert flat.reference is None
    assert len({tick.y for tick in flat.ticks}) == len(flat.ticks)


def _drawn_width(text: str) -> float:
    """Width of axis text in the shipped font, at the chart's 12 units."""
    return sum({" ": 2.8, ",": 3.3, "/": 4.6, ":": 3.5}.get(c, 7.2) for c in text)


both_drawings = pytest.mark.parametrize(
    "frame", [WIDE, NARROW], ids=[WIDE.name, NARROW.name]
)


@both_drawings
@pytest.mark.parametrize(
    "first",
    [
        datetime(2026, 11, 29, 8, 5, tzinfo=UTC),
        datetime(2026, 12, 31, 8, 5, tzinfo=UTC),
    ],
    ids=["november", "new-year"],
)
@pytest.mark.parametrize("per_day", [1, 3])
@pytest.mark.parametrize("count", [1, 2, 3, 5, 12, 25])
def test_axis_dates_never_touch_and_always_show_both_ends(
    count: int, per_day: int, first: datetime, frame: ChartFrame
) -> None:
    labels = [
        (first + timedelta(days=n // per_day, hours=n % per_day)).strftime(
            "%d/%m/%Y %H:%M"
        )
        for n in range(count)
    ]
    geometry = trend_geometry(
        [{"name": "Peso", "values": ["70"] * count}], labels=labels, frame=frame
    )
    axis = geometry.x_labels
    starts = {"start": 0.0, "middle": 0.5, "end": 1.0}
    boxes = []
    for label in axis:
        width = max(_drawn_width(label.label), _drawn_width(label.hour))
        left = label.x - starts[label.anchor] * width
        boxes.append((left, left + width))
    assert all(b[0] - a[1] >= 4 for a, b in itertools.pairwise(boxes)), boxes
    assert boxes[0][0] >= geometry.plot_left
    assert boxes[-1][1] <= geometry.plot_right
    assert [axis[0].label[:5], axis[-1].label[:5]] == [labels[0][:5], labels[-1][:5]]
    # With room for more than the two ends, the axis uses it.
    assert count < 3 or len(axis) > 2
    # What the axis leaves out stays in the table and in each point's own text.
    assert [row.label for row in geometry.rows] == labels
    assert [point.label for point in geometry.series[0].points] == labels


def test_axis_adds_the_hour_only_to_points_that_share_a_day() -> None:
    labels = ["10/11/2026 08:30", "10/11/2026 14:00", "27/12/2026 09:00"]
    weights: list[dict[str, object]] = [{"name": "Peso", "values": ["70", "71", "72"]}]
    geometry = trend_geometry(weights, labels=labels)
    assert [(label.label, label.anchor) for label in geometry.x_labels] == [
        ("10/11 08:30", "start"),
        ("10/11 14:00", "middle"),
        ("27/12", "end"),
    ]
    # The narrow drawing puts the hour under its date and makes room for that line.
    phone = trend_geometry(weights, labels=labels, frame=NARROW)
    assert [(label.label, label.hour) for label in phone.x_labels] == [
        ("10/11", "08:30"),
        ("10/11", "14:00"),
        ("27/12", ""),
    ]
    days = ["10/11/2026 08:30", "11/11/2026 14:00", "27/12/2026 09:00"]
    without = trend_geometry(weights, labels=days, frame=NARROW)
    assert {label.hour for label in without.x_labels} == {""}
    for drawing, lines in ((phone, 2), (without, 1), (geometry, 1)):
        room = drawing.frame.height - drawing.label_line
        assert drawing.label_line - drawing.plot_bottom >= 12
        assert room >= 1.15 * 12 * (lines - 1) + 4
    # Labels that are not dates stay as the caller wrote them.
    months = ["03/2031", "04/2031", "05/2031", "06/2031", "07/2031"]
    monthly = trend_geometry([{"name": "Hb", "values": ["12"] * 5}], labels=months)
    assert [label.label for label in monthly.x_labels] == months


@pytest.mark.parametrize(
    ("labels", "shown"),
    [
        (["31/12/2026 23:50", "01/01/2027 00:10"], ["31/12/26", "01/01/27"]),
        (["25/12/2025 08:30", "25/12/2026 08:30"], ["25/12/25", "25/12/26"]),
        (["01/01/2026 08:00", "31/12/2026 08:00"], ["01/01", "31/12"]),
        (
            ["31/12/2026 08:00", "31/12/2026 14:00", "01/01/2027 08:00"],
            ["31/12/26 08:00", "31/12/26 14:00", "01/01/27"],
        ),
    ],
    ids=["new-year", "same-day-a-year-apart", "one-year", "shared-day"],
)
def test_axis_adds_the_year_only_when_the_points_span_years(
    labels: list[str], shown: list[str]
) -> None:
    geometry = trend_geometry(
        [{"name": "Peso", "values": ["70"] * len(labels)}], labels=labels
    )
    assert [label.label for label in geometry.x_labels] == shown


def test_axis_shows_as_many_dates_as_fit() -> None:
    readings_per_day = [9, 1, 5, 1, 1, 1, 1, 1, 1, 1]
    labels = [
        f"{day:02}/12/2026 {8 + reading:02}:00"
        for day, readings in enumerate(readings_per_day, start=1)
        for reading in range(readings)
    ]
    geometry = trend_geometry(
        [{"name": "Peso", "values": ["70"] * len(labels)}], labels=labels
    )
    # The short "02/12" ends before the wider "01/12 16:00" and leaves more room.
    assert [label.label for label in geometry.x_labels] == [
        "01/12 08:00",
        "02/12",
        "03/12 11:00",
        "06/12",
        "10/12",
    ]


@both_drawings
def test_long_axis_numbers_stay_inside_the_drawing(frame: ChartFrame) -> None:
    geometry = trend_geometry(
        [{"name": "Peso", "values": ["102.1", "102.4"]}],
        labels=["a", "b"],
        frame=frame,
    )
    widest = max(_drawn_width(tick.label) for tick in geometry.ticks)
    assert widest > 32
    assert geometry.plot_left - 8 - widest >= 0
    # Nor do the numbers stand on one another.
    lines = [tick.y for tick in geometry.ticks]
    assert min(above - below for above, below in itertools.pairwise(lines)) > 14


@pytest.mark.parametrize(
    ("series", "labels", "bounds"),
    [
        ([], ["a"], {}),
        ([{"name": "x", "values": ["1"]}] * 7, ["a"], {}),
        ([{"name": "x", "values": ["1", "2"]}], ["a"], {}),
        ([{"name": "x", "values": ["abc"]}], ["a"], {}),
        ([{"name": "x", "values": ["NaN"]}], ["a"], {}),
        ([{"name": "x", "values": [None]}], ["a"], {}),
        ([{"name": "x", "values": ["1"]}], [], {}),
        ([{"name": "x", "values": ["1"]}], ["a"], {"ref_low": "5", "ref_high": "1"}),
    ],
)
def test_malformed_chart_input_is_refused(
    series: list[dict[str, object]],
    labels: list[str],
    bounds: dict[str, str],
) -> None:
    with pytest.raises(ChartDataError):
        trend_geometry(
            series,
            labels=labels,
            ref_low=bounds.get("ref_low"),
            ref_high=bounds.get("ref_high"),
        )


def test_markers_are_distinct_closed_paths_and_numbers_keep_precision() -> None:
    paths = {marker_path(shape, 10, 10) for shape in MARKERS}
    assert len(paths) == len(MARKERS)
    assert all(path.endswith("Z") for path in paths)
    assert display_number(Decimal("13.20")) == "13,20"
    assert display_number(Decimal(6400)) == "6400"


def test_diff_counts_and_fixtures_fail_loudly() -> None:
    assert showcase_fixture("diff_lines") is DIFF_LINES
    assert diff_counts(DIFF_LINES) == {"added": 1, "removed": 1}
    with pytest.raises(KeyError):
        showcase_fixture("real_patients")


def test_chart_include_renders_svg_and_an_equivalent_table() -> None:
    html = render_to_string(
        "includes/components/chart.html",
        {
            "id": "c",
            "title": "Hb",
            "labels": ["25/12/2026 08:30", "26/12/2026 09:00"],
            "series": [{"name": "Hb", "values": ["12.5", "13"]}],
            "ref_low": "12",
            "ref_high": "16",
            "summary": "Resumo",
        },
    )
    assert 'role="img"' in html
    assert re.search(r'points="[0-9.]+,[0-9.]+ [0-9.]+,[0-9.]+"', html)
    assert "<td>12,5</td>" in html
    assert "<td>13</td>" in html
    # One image, drawn for a wide and for a narrow place.
    assert html.count('role="img"') == html.count('<svg class="chart-svg"') == 1
    assert re.findall(r'<g class="(chart-drawing--\w+)"', html) == [
        "chart-drawing--wide",
        "chart-drawing--narrow",
    ]
    assert (
        re.findall(r'text-anchor="(start|end)">(\d[^<]*/[^<]*)<', html)
        == [
            ("start", "25/12"),
            ("end", "26/12"),
        ]
        * 2
    )
    # Its text stands outside the scaled parts, so no width makes it small or large.
    scaled = re.findall(r"<svg viewBox=.*?</svg>", html, re.DOTALL)[:2]
    assert len(scaled) == 2
    assert not any("<text" in part for part in scaled)
    assert not re.search(r'<text x="[^"%]+"|<text [^>]*y="[^"%]+"', html)
    assert '<th scope="row">25/12/2026 08:30</th>' in html
    assert "<title>Hb · 25/12/2026 08:30 · 12,5</title>" in html
    assert 'class="chart-range"' in html
    loading = render_to_string(
        "includes/components/chart.html",
        {"id": "c", "title": "Hb", "state": "loading"},
    )
    assert '<svg class="chart-svg"' not in loading
    assert 'aria-busy="true"' in loading
