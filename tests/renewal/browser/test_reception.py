"""Real reception arrivals, room calls and independently authenticated displays."""

from __future__ import annotations

import json
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import date, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from apps.scheduling.reception import ArrivalReadiness
from django.template.loader import render_to_string
from django.utils.translation import gettext
from playwright.sync_api import expect

from renewal.browser import _first_viewport as first_viewport
from renewal.browser import test_agenda_slice as slice_fixture
from renewal.browser._first_viewport import (
    assert_reflows,
    assert_seen,
    assert_work_starts,
)
from renewal.browser._fixture_secrets import FixtureSecret
from renewal.browser._live_press import (
    hold_answer,
    open_live_agenda,
    press_below_update,
    press_once,
    release_after_replacement,
)
from renewal.browser._live_record import ENDINGS, contact_on
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
)
from renewal.browser._page_wait import evaluate_js, wait_for_js
from renewal.browser.a11y_support import AXE_RUN_JS, AXE_URL
from renewal.browser.engines import full_page_screenshot, held_contact, selected_engine
from renewal.browser.test_agenda import (
    CLINIC_ZONE,
    _enrol,
    _sign_in_physician,
    _sign_in_receptionist,
    agenda_staff,
    desk_day,
)
from renewal.browser.test_agenda_grid import _set_preferences
from renewal.browser.test_agenda_slice import SliceWorld
from renewal.browser.test_realtime import _seed_visit, _today_scene
from renewal.browser.test_workspace_navigation import ENLARGE_JS, MAX_TITLE_TOP_PX

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import Locator, Page, Route, ViewportSize

__all__ = ("agenda_staff",)

NO_OVERFLOW: Final = "document.documentElement.scrollWidth <= innerWidth"
PHONES: Final[tuple[ViewportSize, ...]] = (
    {"width": 375, "height": 812},
    {"width": 390, "height": 844},
)
MAX_ARRIVAL_ROW_PX: Final = 72
MIN_TARGET_PX: Final = 44
# A region that scrolls sideways goes back to its start on every live update.
STRIPS_JS: Final = """() => Array.from(document.querySelectorAll('.reception *'))
  .filter((el) => el.scrollWidth > el.clientWidth + 1
    && ['auto', 'scroll'].includes(getComputedStyle(el).overflowX))
  .map((el) => el.className)"""
# Whatever reaches past its own column, where it would lie over the other one.
SPILLS_JS: Final = """() => ['.reception-main', '.reception-rooms'].flatMap((name) => {
  const column = document.querySelector(name).getBoundingClientRect();
  return Array.from(document.querySelectorAll(name + ' *')).filter((el) =>
    el.checkVisibility() && el.getBoundingClientRect().right > column.right + 0.1
  ).map((el) => [name, el.tagName, el.textContent.trim().slice(0, 30)]);
})"""
# A word on two lines was cut in the middle, which no overflow check can see.
CUT_WORDS_JS: Final = """(part) => {
  const texts = document.createTreeWalker(part, NodeFilter.SHOW_TEXT);
  const cut = [];
  while (texts.nextNode()) {
    const {currentNode} = texts;
    for (const {0: word, index} of currentNode.data.matchAll(/\\S+/g)) {
      const range = document.createRange();
      range.setStart(currentNode, index);
      range.setEnd(currentNode, index + word.length);
      const lines = Array.from(range.getClientRects(), ({top}) => Math.round(top));
      if (new Set(lines).size > 1) cut.push(word);
    }
  }
  return cut;
}"""
# The live connection refetches the board once when it opens; its answer is in.
RECONCILED_JS: Final = """() =>
  document.querySelector('.reception').dataset.realtimeState === 'connected'
  && performance.getEntriesByType('resource').some(({initiatorType, name}) =>
    initiatorType === 'fetch' && name === location.origin + location.pathname)"""
PAINTED_JS: Final = """() => new Promise((resolve) =>
  requestAnimationFrame(() => requestAnimationFrame(resolve)))"""
SENTINELS: Final = (
    FixtureSecret("SINTETICO-SENTINELA-PATIENT"),
    FixtureSecret("Consulta sintética"),
    FixtureSecret("Teleconsulta sintética"),
)


@pytest.fixture(scope="module")
def reception_world(agenda_staff: dict[str, str]) -> SliceWorld:
    """Reuse real scheduling seeds on deterministic dates in this owned database."""
    world = SliceWorld(agenda_staff)
    world.next_day = date(2036, 4, 6)
    with world._owner() as connection:
        connection.execute(
            "INSERT INTO clinic_app.scheduling_resource "
            "(id,organization_id,clinic_id,kind,name,capacity,active) "
            "VALUES (%s,%s,%s,'location','Recepcao sintetica',1,true)",
            [str(uuid4()), agenda_staff["organization"], agenda_staff["clinic_a"]],
        )
        connection.execute(
            "INSERT INTO clinic_app.scheduling_resource "
            "(id,organization_id,clinic_id,kind,name,capacity,active) "
            "VALUES (%s,%s,%s,'room','Sala sintetica de apoio',2,true)",
            [str(uuid4()), agenda_staff["organization"], agenda_staff["clinic_a"]],
        )
    return world


@pytest.fixture(scope="module")
def reception_review_day(reception_world: SliceWorld) -> str:
    """Keep a populated, independent day for every responsive capture."""
    return reception_world.seed_day().day


@pytest.fixture
def sentinel_booking(
    reception_world: SliceWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """Seed real encrypted sentinel names in a room reserved for this scenario."""
    enrol = _enrol
    with monkeypatch.context() as fixture_inputs:
        fixture_inputs.setattr(
            slice_fixture,
            "_enrol",
            lambda connection, staff, _name, clinic: enrol(
                connection, staff, SENTINELS[0], clinic
            ),
        )
        seeded = reception_world.seed_day()
    appointment_ids = [
        identifier for rows in seeded.by_physician.values() for identifier in rows
    ]
    with reception_world._owner() as connection:
        target = connection.execute(
            "SELECT a.id FROM clinic_app.scheduling_appointment a "
            "JOIN clinic_app.scheduling_appointmentresource ar "
            "ON ar.appointment_id=a.id WHERE a.id=ANY(%s::uuid[]) "
            "AND ar.resource_id=%s ORDER BY a.start_at,a.id LIMIT 1",
            [appointment_ids, reception_world.rooms[1]],
        ).fetchone()
    assert target is not None
    return seeded.day, str(target[0])


_DESK: Final[ContextVar[ExitStack]] = ContextVar("reception_desk")


@pytest.fixture
def reception_page(
    renewal_page: Page,
    renewal_base_url: str,
    reception_world: SliceWorld,
) -> Iterator[Page]:
    """Keep browser authority in cookies and close every scene in its owner fixture."""
    _sign_in_receptionist(renewal_page, renewal_base_url, reception_world.staff)
    goto_settled(renewal_page, _url(renewal_base_url, reception_world))
    with ExitStack() as stack:
        token = _DESK.set(stack)
        try:
            yield renewal_page
        finally:
            _DESK.reset(token)


def _url(base_url: str, world: SliceWorld) -> str:
    return f"{base_url}/scheduling/clinics/{world.staff['clinic_a']}/reception/"


def _settle_board(page: Page) -> None:
    """Await the refresh that the live connection starts on every new page.

    Its answer replaces the board or, with a form in use, shows a notice above it.
    A click that begins before that and ends after it misses the moved button.
    """
    wait_for_js(page, RECONCILED_JS)
    evaluate_js(page, PAINTED_JS)


def _open_board(page: Page, url: str) -> None:
    goto_settled(page, url)
    _settle_board(page)


def _day(page: Page, day: str) -> None:
    # Both desks in a scene share the same clinic and appointment date.
    _DESK.get().enter_context(desk_day(day))
    page.locator("#reception-day").fill(day)
    page.get_by_role("button", name=gettext("Open day"), exact=True).focus()
    with expect_document(page):
        page.keyboard.press("Enter")
    _settle_board(page)


def _arrival(page: Page, appointment: str) -> None:
    selected_day = page.locator("#reception-day").input_value()
    form = page.locator(
        ".reception-arrival form:has("
        f"input[name=appointment_id][value='{appointment}'])"
    )
    button = form.get_by_role("button", name=gettext("Register arrival"), exact=True)
    button.focus()
    with expect_document(page):
        page.keyboard.press("Enter")
    expect(page.locator(".reception-ticket").first).to_be_visible()
    expect(page.locator("#reception-day")).to_have_value(selected_day)
    expect(form).to_have_count(0)
    expect(page.locator(".feedback--success")).to_be_focused()
    expect(page.locator("main button:not(.button--secondary)")).to_have_count(1)
    _settle_board(page)


def _broadcast_delay(page: Page, minutes: int) -> None:
    """Announce a delay as a person does: open the form when it is closed."""
    field = page.locator("input[name=minutes]").first
    if not field.is_visible():
        page.locator("details:has(input[name=minutes]) > summary").click()
    field.fill(str(minutes))
    with expect_document(page):
        page.keyboard.press("Enter")


def _issued_token(page: Page) -> FixtureSecret:
    """Read the one-time device token on the page that just issued it.

    The realtime ``ready`` reconciles the new page. With the token shown,
    reception.js reveals the stale notice above the board and moves the token
    summary down. A click whose pointerdown lands before that move and whose
    pointerup lands after it is lost, because Playwright checks only the first
    event's hit target. So await the handshake, then click a settled page.
    """
    expect(page.locator(".reception")).to_have_attribute(
        "data-realtime-state", "connected"
    )
    disclosure = page.get_by_text(gettext("Show device token"), exact=True)
    disclosure.click()
    token = FixtureSecret(
        page.get_by_role(
            "textbox", name=gettext("Device token — shown only once"), exact=True
        ).input_value()
    )
    disclosure.click()
    return token


def _axe(page: Page, base_url: str, output: Path) -> None:
    page.add_script_tag(url=base_url + AXE_URL)
    violations = evaluate_js(page, AXE_RUN_JS)
    output.write_text(json.dumps(violations, indent=2) + "\n")
    assert violations == []


def _paused_views(page: Page, pause: Locator, root: Path) -> None:
    codes = page.locator(".waiting-tickets li").first.locator("strong, span")
    expect(codes).to_have_count(2)
    for code in codes.all():
        size = evaluate_js(code, "el => parseFloat(getComputedStyle(el).fontSize)")
        assert size >= 32
    full_page_screenshot(page, root / "paused-display.png")
    for width in (375, 768, 1280):
        page.set_viewport_size({"width": width, "height": 900})
        expect(pause).to_have_attribute("aria-pressed", "true")
        full_page_screenshot(page, root / f"paused-display-{width}.png")
    page.emulate_media(forced_colors="active")
    assert evaluate_js(page, "matchMedia('(forced-colors: active)').matches")
    assert (
        evaluate_js(pause, "button => getComputedStyle(button).textDecorationLine")
        == "underline"
    )
    full_page_screenshot(page, root / "paused-display-forced-colors.png")
    page.emulate_media(forced_colors="none")


def _assert_work_starts_on_phones(page: Page, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the budget at a desk and on both phones."""
    for phone in PHONES:
        with monkeypatch.context() as size:
            size.setattr(first_viewport, "PHONE", phone)
            assert_work_starts(page)


def _add_room(world: SliceWorld, name: str, capacity: int) -> None:
    with world._owner() as connection:
        connection.execute(
            "INSERT INTO clinic_app.scheduling_resource "
            "(id,organization_id,clinic_id,kind,name,capacity,active) "
            "VALUES (%s,%s,%s,'room',%s,%s,true)",
            [
                str(uuid4()),
                world.staff["organization"],
                world.staff["clinic_a"],
                name,
                capacity,
            ],
        )


def _call(page: Page, form: Locator, room: str, unit: int) -> None:
    form.locator("select").select_option(label=room)
    form.locator("input[name=unit]").fill(str(unit))
    click_to_navigate(form.get_by_role("button", name=gettext("Call to room")))
    _settle_board(page)


def test_a_phone_shows_the_next_caller_and_starts_with_the_work(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This scene comes first, while nobody has a ticket in the module's clinic.

    Its three tickets end up in a room of their own, so later scenes find nobody
    waiting. Opening the day again leaves the message of the last answer behind.
    """
    page, world = reception_page, reception_world
    own_room = "Sala sintetica final"
    _add_room(world, own_room, 3)
    seeded = world.seed_day()
    _open_board(page, _url(renewal_base_url, world))
    _day(page, seeded.day)
    rows = page.locator(".reception-queue-row")

    # Each seeded visit has its own row, including visits at the same time.
    visits = [visit for group in seeded.by_physician.values() for visit in group]
    arrivals = page.locator(".reception-arrival")
    expect(arrivals).to_have_count(len(visits))
    shown = arrivals.evaluate_all("""rows => rows.map(row =>
        row.querySelector('form.reception-inline input[name=appointment_id]').value
    )""")
    assert sorted(shown) == sorted(visits)

    # Nobody waits, so the work is the first arrival.
    expect(rows).to_have_count(0)
    expect(page.locator("[data-work-start]")).to_have_class("reception-arrival")
    _assert_work_starts_on_phones(page, monkeypatch)

    for visit in seeded.by_physician[world.physicians[2]][:3]:
        _arrival(page, visit)
    _day(page, seeded.day)
    expect(rows).to_have_count(3)
    expect(page.locator("[data-work-start]")).to_have_class(
        "reception-queue-row reception-next"
    )
    _assert_work_starts_on_phones(page, monkeypatch)
    for width in (768, 1024, 1280):
        page.set_viewport_size({"width": width, "height": 1000})
        assert evaluate_js(page, STRIPS_JS) == []
        assert_seen(rows.locator("h3, button"))

    page.set_viewport_size(PHONES[0])
    waiting = [ticket.split()[0] for ticket in rows.locator("h3").all_text_contents()]
    upcoming = page.locator(".reception-next")
    for unit, ticket in enumerate(waiting, start=1):
        assert_seen(upcoming.locator("h3, button"))
        expect(upcoming.locator(".reception-ticket")).to_have_text(ticket)
        assert [row.is_visible() for row in rows.all()] == [True, False, False]
        _call(page, upcoming, own_room, unit)
        _day(page, seeded.day)
        if unit == 1:
            root = renewal_artifact_root / "reception"
            root.mkdir(mode=0o700, exist_ok=True)
            page.screenshot(path=str(root / "next-caller-375.png"))
    expect(upcoming).to_have_count(0)
    page.locator(".queue-open").click()
    assert [row.is_visible() for row in rows.all()] == [True, True, True]


def _heaviest_board(*, waiting: bool) -> str:
    """Render the board of a late evening with every exception and two desks.

    Late visits, blocked rooms and open tasks are named only today, and a clinic
    has no visits left to book today at night. So the instant is fixed here.
    """
    instant = datetime(2031, 12, 31, 23, 45, tzinfo=ZoneInfo(CLINIC_ZONE))
    visit = SimpleNamespace(
        pk=uuid4(),
        status="scheduled",
        revision=1,
        patient=SimpleNamespace(full_name="Paciente Sintético"),
    )
    arrival = SimpleNamespace(
        appointment=visit,
        time="09:00",
        late=True,
        can_arrive=True,
        room_conflict=True,
        command_id=uuid4(),
        readiness=ArrivalReadiness(
            0, 2, payment_pending=False, identity_document_recorded=False
        ),
    )
    desks = [SimpleNamespace(pk=uuid4(), name=name) for name in ("Térreo", "Anexo")]
    room = SimpleNamespace(pk=uuid4(), name="Consultório 1")
    ticket = SimpleNamespace(
        pk=uuid4(),
        ticket_code="A128",
        state="waiting",
        revision=1,
        location=desks[0],
        room=None,
        appointment=visit,
    )
    screen = SimpleNamespace(
        clinic=SimpleNamespace(timezone=CLINIC_ZONE),
        day=instant.date(),
        is_today=True,
        late_count=14,
        conflict_count=11,
        pending_tasks=23,
        locations=desks,
        rooms=[SimpleNamespace(room=room, unit=1, state="cleaning", revision=1)],
    )
    with patch("django.template.defaulttags.datetime") as clock:
        clock.now.side_effect = instant.astimezone
        return render_to_string(
            "scheduling/partials/reception_board.html",
            {
                "screen": screen,
                "arrivals": [(arrival, "ana.sintetica", None)],
                "visit_count": 40,
                "waiting_count": int(waiting),
                "queue": [ticket] if waiting else [],
                "queue_rows": [(ticket, "ana.sintetica", None)] if waiting else [],
                "next_call": ticket.pk if waiting else None,
                "first_call": ticket.pk if waiting else None,
                "first_arrival": visit.pk,
                "several_locations": True,
                "can_manage_reception": True,
                "csrf_token": "synthetic",
            },
        )


@pytest.mark.parametrize("waiting", [True, False], ids=["waiting", "nobody-waiting"])
def test_the_heaviest_day_keeps_the_phone_budget_and_desk_row_height(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    waiting: bool,
) -> None:
    page = reception_page
    url = _url(renewal_base_url, reception_world)
    board = _heaviest_board(waiting=waiting)

    def serve(route: Route) -> None:
        if not route.request.is_navigation_request():
            route.fulfill(body=board, content_type="text/html; charset=utf-8")
            return
        response = route.fetch()
        before, rest = response.text().split('<div id="reception-board">', 1)
        after = rest.split("</main>", 1)[1]
        route.fulfill(
            response=response, body=f"{before}{board}</section></main>{after}"
        )

    page.route(url, serve)
    try:
        _open_board(page, url)
        tasks = gettext("%(count)s pending tasks") % {"count": 23}
        assert assert_seen(page.locator(".reception-exceptions")) == [
            f"{gettext('Overdue')}: 14 {gettext('Room unavailable')}: 11 {tasks}"
        ]
        _assert_work_starts_on_phones(page, monkeypatch)

        # At a desk the list of arrival desks stands beside its button.
        page.set_viewport_size({"width": 1440, "height": 900})
        row = page.locator(".reception-arrival")
        desk = page.get_by_label(gettext("Arrival location"), exact=True)
        button = row.get_by_role("button", name=gettext("Register arrival"))
        expect(row.get_by_role("button", name=gettext("Mark no-show"))).to_be_visible()
        assert_seen(row.locator(".badge, button"))
        boxes = [part.bounding_box() for part in (row, desk, button)]
        whole, choice, action = (box for box in boxes if box is not None)
        assert whole["height"] <= MAX_ARRIVAL_ROW_PX, whole
        assert min(choice["height"], action["height"]) >= MIN_TARGET_PX
        assert choice["y"] == action["y"]
        assert choice["x"] + choice["width"] <= action["x"]
    finally:
        page.unroute(url, serve)


def _call_after_rearrival(desk: Page, visit: Locator) -> None:
    """A native desk keeps its first form while the live desk gets a new ticket."""
    browser = desk.context.browser
    assert browser is not None
    with browser.new_context(
        storage_state=desk.context.storage_state(),
        locale="pt-BR",
        java_script_enabled=False,
    ) as context:
        stale = context.new_page()
        goto_settled(stale, desk.url)
        old = stale.locator(".reception-ticket").inner_text()
        click_to_navigate(desk.get_by_role("button", name=gettext("Undo arrival")))
        _settle_board(desk)
        click_to_navigate(visit.get_by_role("button", name=gettext("Register arrival")))
        _settle_board(desk)
        current = desk.locator(".reception-ticket").inner_text()
        assert current != old
        click_to_navigate(desk.get_by_role("button", name=gettext("Call to room")))
        _settle_board(desk)
        click_to_navigate(stale.get_by_role("button", name=gettext("Undo arrival")))
        expect(stale.locator(".feedback--error")).to_contain_text(
            "Esta chegada já foi desfeita"
        )
        expect(stale.locator(".reception-ticket")).to_have_text(current)
        expect(stale.locator(".reception-queue-row")).to_contain_text(gettext("Called"))


def test_today_releases_the_room_on_the_live_reception_desk(
    renewal_page: Page, renewal_base_url: str, agenda_staff: dict[str, str]
) -> None:
    staff = _today_scene(agenda_staff)
    _seed_visit(staff, "Sintetico Dia", after=60)
    _seed_visit(staff, "Sintetico Outro", after=90)
    clinic = staff["clinic_a"]
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true),"
            " set_config('app.current_user_id', %s, true)",
            [staff["organization"], staff["receptionist_id"]],
        )
        for kind in ("location", "room"):
            conn.execute(
                "INSERT INTO clinic_app.scheduling_resource "
                "(id,organization_id,clinic_id,kind,name,capacity,active) "
                "VALUES (%s,%s,%s,%s,%s,1,true)",
                [str(uuid4()), staff["organization"], clinic, kind, f"Dia {kind}"],
            )
    desk = renewal_page
    _sign_in_receptionist(desk, renewal_base_url, staff)
    _open_board(desk, f"{renewal_base_url}/scheduling/clinics/{clinic}/reception/")
    wrong = desk.locator(".reception-arrival").filter(has_text="Sintetico Outro")
    right = desk.locator(".reception-arrival").filter(has_text="Sintetico Dia")
    click_to_navigate(wrong.get_by_role("button", name=gettext("Register arrival")))
    _settle_board(desk)
    first_ticket = desk.locator(".reception-ticket").inner_text()
    undo = desk.get_by_role("button", name=gettext("Undo arrival"))
    click_to_navigate(undo)
    _settle_board(desk)
    expect(desk.locator(".reception-ticket")).to_have_count(0)
    expect(wrong.locator('[data-visit-state="scheduled"]')).to_be_visible()
    expect(desk.locator(".feedback--success")).to_contain_text("Chegada desfeita")
    click_to_navigate(right.get_by_role("button", name=gettext("Register arrival")))
    _settle_board(desk)
    expect(desk.locator(".reception-ticket")).not_to_have_text(first_ticket)
    _call_after_rearrival(desk, right)
    expect(undo).to_have_count(0)
    room = desk.locator(".reception-room")
    expect(room).to_contain_text(gettext("Occupied"))
    browser = desk.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR") as context:
        doctor = context.new_page()
        _sign_in_physician(doctor, renewal_base_url, staff)
        goto_settled(doctor, f"{renewal_base_url}/clinics/{clinic}/today/")
        click_to_navigate(doctor.locator(".today-next button"))
        expect(desk.locator('[data-visit-state="in_progress"]')).to_be_visible()
        doctor.locator('button[value="close"]').click()
        # She wrote no note, so the page asks before it closes the visit.
        answer = doctor.locator("#context-switch-dialog [data-context-discard]")
        click_to_navigate(answer)
        expect(doctor.locator('[data-encounter-state="closed"]')).to_be_visible()
        expect(room.locator("select")).to_have_value("available")
        expect(right).to_have_count(0)
        expect(wrong.locator('[data-visit-state="scheduled"]')).to_be_visible()


def test_arrive_queue_call_to_room_with_native_keyboard_forms(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    seeded = reception_world.seed_day()
    root = renewal_artifact_root / "reception"
    root.mkdir(mode=0o700, exist_ok=True)
    size: ViewportSize = {"width": 1280, "height": 900}
    browser = reception_page.context.browser
    assert browser is not None
    context = browser.new_context(
        storage_state=reception_page.context.storage_state(),
        locale="pt-BR",
        viewport=size,
        record_video_dir=str(root / "video"),
        record_video_size=size,
    )
    page = context.new_page()
    video = page.video
    try:
        goto_settled(page, _url(renewal_base_url, reception_world))
        _day(page, seeded.day)
        _arrival(page, seeded.by_physician[reception_world.physicians[0]][0])
        page.locator(".reception-call select[name=room_id]").first.select_option(
            reception_world.rooms[0]
        )
        call = page.get_by_role(
            "button", name=gettext("Call to room"), exact=True
        ).first
        call.focus()
        with expect_document(page):
            page.keyboard.press("Enter")
        expect(page.locator(".reception-queue-row").first).to_contain_text(
            gettext("Called")
        )
        expect(page.locator(".reception-room").first).to_contain_text(
            gettext("Occupied")
        )
        expect(page.locator("#reception-day")).to_have_value(seeded.day)
        full_page_screenshot(page, root / "called-desktop.png")
        _axe(page, renewal_base_url, root / "axe-called.json")
    finally:
        context.close()
        if video is not None:
            video.save_as(root / "reception.webm")
        (root / "happy-cleanup.json").write_text(
            json.dumps({"browser_context_closed": True}) + "\n"
        )


def test_display_has_no_phi_and_revocation_matches_forged_token(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    sentinel_booking: tuple[str, str],
) -> None:
    root = renewal_artifact_root / "reception"
    root.mkdir(mode=0o700, exist_ok=True)
    _day(reception_page, sentinel_booking[0])
    expect(reception_page.locator(".reception-arrival").first).to_contain_text(
        SENTINELS[0]
    )
    _arrival(reception_page, sentinel_booking[1])
    reception_page.locator(".reception-call select[name=room_id]").last.select_option(
        reception_world.rooms[1]
    )
    click_to_navigate(
        reception_page.get_by_role(
            "button", name=gettext("Call to room"), exact=True
        ).last
    )
    expect(
        reception_page.locator(".reception-queue-row").filter(has_text=SENTINELS[0])
    ).to_contain_text(gettext("Called"))
    _settle_board(reception_page)
    reception_page.locator("details").filter(
        has=reception_page.get_by_text(gettext("Waiting display devices"), exact=True)
    ).locator("summary").click()
    click_to_navigate(
        reception_page.get_by_role(
            "button", name=gettext("Issue display token"), exact=True
        )
    )
    token = _issued_token(reception_page)
    browser = reception_page.context.browser
    assert browser is not None
    context = browser.new_context(locale="pt-BR")
    page = context.new_page()
    try:
        response = goto_settled(page, renewal_base_url + "/waiting-display/")
        assert response is not None
        absent = response.body()
        forged_response = context.request.get(
            renewal_base_url + "/waiting-display/",
            headers={"Authorization": "Bearer " + "x" * 43},
        )
        assert (response.status, forged_response.status) == (403, 403)
        assert forged_response.body() == absent
        page.locator("#display-token").fill(token)
        click_to_navigate(
            page.get_by_role("button", name=gettext("Connect display"), exact=True)
        )
        expect(page.get_by_role("heading", name=gettext("Now calling"))).to_be_visible()
        assert all(sentinel not in page.content() for sentinel in (*SENTINELS, token))
        full_page_screenshot(page, root / "public-display.png")
        _axe(page, renewal_base_url, root / "axe-display.json")
        pause = page.get_by_role("button", name=gettext("Pause automatic updates"))
        pause.click()
        expect(pause).to_have_attribute("aria-pressed", "true")
        _paused_views(page, pause, root)
        goto_settled(reception_page, _url(renewal_base_url, reception_world))
        reception_page.locator("details").filter(
            has=reception_page.get_by_text(
                gettext("Waiting display devices"), exact=True
            )
        ).locator("summary").click()
        evaluate_js(
            reception_page,
            "document.body.dispatchEvent(new CustomEvent('rt:queue'))",
        )
        expect(reception_page.locator("[data-reception-stale]")).to_be_visible()
        expect(reception_page.locator(".reception-section[open]")).to_have_attribute(
            "open", ""
        )
        click_to_navigate(
            reception_page.get_by_role(
                "button", name=gettext("Revoke device"), exact=True
            ).last
        )
        with page.expect_response(
            lambda result: result.url == renewal_base_url + "/waiting-display/"
        ) as revoked:
            pause.click()
        assert revoked.value.status == 403
        expect(
            page.get_by_role("heading", name=gettext("Device disconnected"))
        ).to_be_visible()
        assert revoked.value.body() == absent
        full_page_screenshot(page, root / "revoked-display.png")
        (root / "display-privacy.json").write_text(
            json.dumps(
                {
                    "sentinel_scan": "passed",
                    "forged_status": 403,
                    "revoked_status": 403,
                    "staff_cookie_required": False,
                },
                indent=2,
            )
            + "\n"
        )
    finally:
        context.close()


@pytest.mark.parametrize(
    "action", ["mouse", "touch"] if selected_engine() == "chromium" else ["mouse"]
)
def test_live_press_one_row_scroll(
    reception_page: Page, reception_review_day: str, action: str
) -> None:
    """An unrelated scroll moves the next button under a stationary pointer."""
    browser = reception_page.context.browser
    assert browser is not None
    with browser.new_context(
        has_touch=True,
        storage_state=reception_page.context.storage_state(),
        service_workers="block",
    ) as context:
        page = context.new_page()
        goto_settled(page, reception_page.url)
        _day(page, reception_review_day)
        buttons = page.locator(".reception-arrival button[type=submit]")
        first, second = buttons.nth(5), buttons.nth(6)
        first.evaluate("b => b.scrollIntoView({block:'center'})")
        page.evaluate(PAINTED_JS)
        x, y, delta = buttons.evaluate_all("""buttons => {
          const a = buttons[5].getBoundingClientRect();
          const b = buttons[6].getBoundingClientRect();
          window.hit = () => document.elementFromPoint(a.x+a.width/2, a.y+a.height/2)
            ?.closest('button');
          window.clicks = window.submits = 0;
          document.addEventListener("click", () => window.clicks++, true);
          document.addEventListener("submit", () => window.submits++, true);
          return [a.x+a.width/2, a.y+a.height/2, b.y-a.y];
        }""")
        posts: list[str] = []

        def intercept(route: Route) -> None:
            posts.extend(parse_qs(route.request.post_data or "")["appointment_id"])
            route.fulfill(status=204)

        page.route(page.url, intercept)
        assert first.evaluate("b => hit() === b")
        with held_contact(page, x, y, mouse=action == "mouse"):
            page.evaluate("dy => scrollBy(0,dy)", delta)
            page.evaluate(PAINTED_JS)
            assert second.evaluate("b => hit() === b")
        page.evaluate(PAINTED_JS)
        assert len(posts) == 0
        assert page.evaluate("[clicks, submits]") == [0, 0]
        expected = second.evaluate("b => b.form.elements.appointment_id.value")
        with page.expect_request(lambda req: req.is_navigation_request()) as sent:
            if action == "touch":
                second.tap()
            else:
                second.click()
        assert sent.value.method == "POST"
        assert parse_qs(sent.value.post_data or "")["appointment_id"] == [expected]
        assert page.evaluate("[clicks, submits]") == [1, 1]


@pytest.fixture
def wrapping_day(reception_world: SliceWorld, width: int) -> Iterator[str]:
    # These names wrap in the fallback face but fit in Plex at each width.
    suffix = {
        1280: "de Albuquerque Oliveira Mendes de Cavalcante Nascimento Lima",
        768: "Wellington",
        390: "de Rodrigues",
    }[width]
    enrol = _enrol
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(
            slice_fixture,
            "_enrol",
            lambda conn, staff, name, clinic: enrol(
                conn,
                staff,
                f"{name} {suffix}",
                clinic,
            ),
        )
        day = reception_world.seed_day().day
    # Keep the desk selector present even in a runner with no prior locations.
    location = str(uuid4())
    staff = reception_world.staff
    with reception_world._owner() as conn:
        conn.execute(
            "INSERT INTO clinic_app.scheduling_resource "
            "(id,organization_id,clinic_id,kind,name,capacity,active) "
            "VALUES (%s,%s,%s,'location','Anexo',1,true)",
            [location, staff["organization"], staff["clinic_a"]],
        )
    try:
        yield day
    finally:
        with reception_world._owner() as conn:
            conn.execute(
                "UPDATE clinic_app.scheduling_resource SET active=false WHERE id=%s",
                [location],
            )


def _arrival_positions(page: Page) -> list[dict[str, float]]:
    # A connected stream isn't a paint barrier. Measure both layouts after
    # paint without scrolling, so font loading cannot adjust a scroll anchor.
    page.evaluate(PAINTED_JS)
    buttons = page.locator(".reception-arrival button[type=submit]")
    positions: list[dict[str, float]] = buttons.evaluate_all(
        """buttons => buttons.map(button => {
          const {left,right,top,bottom} = button.getBoundingClientRect();
          return {left,right,top,bottom};
        })"""
    )
    return positions


def _watch_arrival(page: Page, x: float, y: float) -> None:
    page.evaluate(
        """([x,y]) => {
          const appointment = target =>
            target?.closest("button")?.form?.elements.appointment_id.value;
          window.hit = () => appointment(document.elementFromPoint(x,y));
          window.submitted = [];
          document.addEventListener("pointerdown", event => {
            window.down = appointment(event.target);
            window.loadingAtDown = document.fonts.status === "loading";
          }, {once:true, capture:true});
          document.addEventListener("pointerup", () => { window.up = hit(); },
            {once:true, capture:true});
          document.addEventListener("submit", e =>
            submitted.push(e.target.elements.appointment_id.value), true);
        }""",
        [x, y],
    )


def _exchange_fonts(page: Page, fonts: list[Route], appointment: str) -> None:
    # CDP can acknowledge dispatch before the page observes contact.
    wait_for_js(page, "'down' in window")
    assert page.evaluate("[down, loadingAtDown]") == [appointment, True]
    for font in fonts:
        font.continue_()
    page.evaluate("document.fonts.ready.then(() => true)")
    page.evaluate(PAINTED_JS)


@pytest.mark.parametrize("width", [1280, 768, 390])
def test_live_press_font_arrival(
    reception_page: Page,
    wrapping_day: str,
    width: int,
) -> None:
    """A real typeface swap can put another arrival at the same point."""
    browser = reception_page.context.browser
    assert browser is not None
    # The other widths need the full list to locate the adjacent hit.
    viewport: ViewportSize = {"width": width, "height": 1200 if width == 768 else 12000}
    with reception_page.expect_response(
        lambda r: r.request.is_navigation_request() and r.request.method == "POST"
    ) as document:
        _day(reception_page, wrapping_day)
    html = document.value.body()
    with browser.new_context(
        viewport=viewport,
        has_touch=True,
        service_workers="block",
        reduced_motion="reduce",
        storage_state=reception_page.context.storage_state(),
    ) as desk:
        desk.add_init_script("""window.addEventListener("rt:poll",
          event => event.stopPropagation(), true)""")
        fonts: list[Route] = []
        posts: list[str] = []

        def hold(route: Route) -> None:
            fonts.append(route)

        def serve(route: Route) -> None:
            if route.request.method == "GET":
                route.fulfill(body=html, content_type="text/html; charset=utf-8")
            else:
                posts.extend(parse_qs(route.request.post_data or "")["appointment_id"])
                route.fulfill(status=204)

        desk.route(reception_page.url, serve)
        ruler = desk.new_page()
        goto_settled(ruler, reception_page.url)
        expect(ruler.locator(".reception")).to_have_attribute(
            "data-realtime-state", "connected"
        )
        ruler.evaluate("document.fonts.ready.then(() => true)")
        loaded = _arrival_positions(ruler)
        ruler.close()
        page = desk.new_page()
        page.route("**/*.woff2", hold)
        goto_settled(page, reception_page.url, wait_until="domcontentloaded")
        expect(page.locator(".reception")).to_have_attribute(
            "data-realtime-state", "connected"
        )
        assert len(fonts) == 2
        wait_for_js(page, "document.fonts.status === 'loading'")
        before = _arrival_positions(page)
        assert len(before) == len(loaded) == 40
        # Aim well inside both buttons, using the second page only as a ruler.
        overlap, index, x, y = max(
            (
                min(a["bottom"], b["bottom"]) - max(a["top"], b["top"]),
                i,
                (max(a["left"], b["left"]) + min(a["right"], b["right"])) / 2,
                (max(a["top"], b["top"]) + min(a["bottom"], b["bottom"])) / 2,
            )
            for i, a in enumerate(before)
            for j, b in enumerate(loaded)
            if abs(i - j) == 1 and 0 < a["top"] < a["bottom"] < viewport["height"]
        )
        assert overlap > 4, (width, overlap)
        buttons = page.locator(".reception-arrival button[type=submit]")
        ids = buttons.evaluate_all(
            "bs => bs.map(b => b.form.elements.appointment_id.value)"
        )
        _watch_arrival(page, x, y)
        assert page.evaluate("hit()") == ids[index]
        with held_contact(page, x, y):
            _exchange_fonts(page, fonts, ids[index])
            assert _arrival_positions(page) == loaded
            assert abs(ids.index(page.evaluate("hit()")) - index) == 1
        wait_for_js(page, "'up' in window")
        assert page.evaluate("up") == page.evaluate("hit()")
        page.evaluate(PAINTED_JS)
        assert len(posts) == 0, "the font swap must not submit any appointment"
        assert page.evaluate("submitted.length") == 0


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("screen", ["agenda", "reception"])
def test_live_press_moved_record(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    screen: str,
    ending: str,
) -> None:
    """Another desk moves A away and puts B in A's old slot during contact."""
    world, base = reception_world, renewal_base_url
    seeded = world.seed_day()
    # 08:00 is unique across practitioners. A tie would change the row's
    # position depending on the two appointments' random ids.
    first, second = seeded.by_physician[world.physicians[0]][1:3]
    path = slice_fixture._path(world, "htmx", seeded.day)
    peer = reception_page
    slice_fixture._open(peer, base, path, "htmx")
    slice_fixture._connected(peer)
    browser = peer.context.browser
    assert browser is not None
    with browser.new_context(has_touch=True, service_workers="block") as context:
        page = context.new_page()
        _sign_in_receptionist(page, base, world.staff)
        if screen == "agenda":
            _DESK.get().enter_context(desk_day(seeded.day))
            open_live_agenda(page, base, world.staff, seeded.day)
            selector = 'button[value="arrive"]'
        else:
            url = _url(base, world)
            goto_settled(page, url)
            with page.expect_response(
                lambda r: r.url == url and r.request.headers.get("hx-request") == "true"
            ):
                _day(page, seeded.day)
            selector = 'button[type="submit"]'
        source = page.locator(f'form:has([name=appointment_id][value="{first}"])')
        with contact_on(source.locator(selector), second, ending):
            _move_grid_pair(peer, seeded.day, first, second)


@pytest.mark.parametrize("action", ["mouse", "touch"])
def test_live_press_open_dialog(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    action: str,
) -> None:
    world, base, peer = reception_world, renewal_base_url, reception_page
    seeded = world.seed_day()
    first = seeded.by_physician[world.physicians[0]][1]
    path = slice_fixture._path(world, "htmx", seeded.day)
    slice_fixture._open(peer, base, path, "htmx")
    slice_fixture._connected(peer)
    browser = peer.context.browser
    assert browser is not None
    with browser.new_context(
        has_touch=True, viewport={"width": 1440, "height": 900}
    ) as desk:
        page = desk.new_page()
        _sign_in_receptionist(page, base, world.staff)
        with page.expect_response(slice_fixture._is_refetch("htmx", seeded.day)):
            slice_fixture._open(page, base, path, "htmx")
        slice_fixture._connected(page)
        for tab in (peer, page):
            slice_fixture._slot_link(tab, first).click()
            tab.locator("[data-move-start]").select_option("08:30")
        hold_answer(page, action)
        with slice_fixture._own_move(peer, "htmx", seeded.day):
            peer.locator("[data-move-confirm]").click()
        with page.expect_response(slice_fixture._is_move("htmx")) as moved:
            press_below_update(page.locator("[data-move-confirm]"), action)
        assert moved.value.status == 409
        body = parse_qs(moved.value.request.post_data or "")
        assert body["appointment_id"] == [first]
        expect(page.locator("[data-move-dialog]")).not_to_be_visible()


@pytest.mark.parametrize("outside", [False, True])
def test_live_press_grid_refetch(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    outside: bool,
) -> None:
    """Touch opens the original appointment. A lost mouse release frees the grid."""
    world, base, peer = reception_world, renewal_base_url, reception_page
    seeded = world.seed_day()
    first, second = seeded.by_physician[world.physicians[0]][1:3]
    path = slice_fixture._path(world, "htmx", seeded.day)
    slice_fixture._open(peer, base, path, "htmx")
    slice_fixture._connected(peer)
    browser = peer.context.browser
    assert browser is not None
    with browser.new_context(has_touch=True, service_workers="block") as context:
        page = context.new_page()
        _sign_in_receptionist(page, base, world.staff)
        refetch = slice_fixture._is_refetch("htmx", seeded.day)
        with page.expect_response(refetch):
            slice_fixture._open(page, base, path, "htmx")
        slice_fixture._connected(page)
        original = slice_fixture._slot_link(page, first)
        original.hover()
        page.evaluate("""() => {
          window.gridHints = window.gridReads = 0;
          document.body.addEventListener('rt:agenda', () => window.gridHints++);
          document.addEventListener('htmx:beforeRequest', () => window.gridReads++);
        }""")
        if outside:
            page.clock.install()
            page.mouse.down()
            page.mouse.move(-5, -5)
            _move_grid_pair(peer, seeded.day, first, second, page)
            page.clock.fast_forward(5000)
            expect(original).to_have_attribute("data-start", "08:30")
            page.mouse.up()
        else:
            x, y = original.evaluate("""node => {
              const r = node.getBoundingClientRect();
              return [r.left + r.width / 2, r.top + r.height / 2];
            }""")
            with held_contact(page, x, y):
                _move_grid_pair(peer, seeded.day, first, second, page)
                expect(original).to_have_attribute("data-start", "08:00")
            expect(page.locator("[data-move-dialog]")).to_be_visible()
            expect(
                page.locator("[data-move-form] [name=appointment_id]")
            ).to_have_value(first)
            expect(page.locator("[data-move-conflict]")).to_be_visible()
        expect(slice_fixture._slot_link(page, second)).to_have_attribute(
            "data-start", "08:00"
        )
        assert page.evaluate("window.gridReads") == 1


def _move_grid_pair(
    peer: Page, day: str, first: str, second: str, observer: Page | None = None
) -> None:
    moves = ((first, "08:30"), (second, "08:00"))
    for count, (appointment, slot) in enumerate(moves, 1):
        slice_fixture._slot_link(peer, appointment).click()
        peer.locator("[data-move-start]").select_option(slot)
        with slice_fixture._own_move(peer, "htmx", day):
            peer.locator("[data-move-confirm]").click()
        if observer:
            wait_for_js(observer, f"window.gridHints === {count}")
            assert observer.evaluate("window.gridReads") == 0


def test_live_press_abandoned_outside_catches_up(
    reception_page: Page, reception_world: SliceWorld, renewal_base_url: str
) -> None:
    world = reception_world
    seeded = world.seed_day()
    _day(reception_page, seeded.day)
    browser = reception_page.context.browser
    assert browser is not None
    with browser.new_context() as desk:
        page = desk.new_page()
        page.clock.install()
        _sign_in_receptionist(page, renewal_base_url, world.staff)
        agenda = open_live_agenda(page, renewal_base_url, world.staff, seeded.day)
        page.locator('button[value="arrive"]').first.hover()
        page.mouse.down()
        page.mouse.move(-5, -5)
        page.mouse.up()
        page.evaluate("""() => {
          document.body.addEventListener("rt:agenda", () => window.hinted = true);
          window.reads = 0;
          document.addEventListener("htmx:beforeRequest", () => window.reads++);
        }""")
        # Chromium can deliver the outside up. Firefox can omit it. In both
        # cases exactly one read must land without returning to the window.
        with page.expect_response(agenda):
            _arrival(reception_page, seeded.by_physician[world.physicians[0]][1])
            wait_for_js(page, "window.hinted")
            page.clock.fast_forward(5000)
        expect(page.locator('[data-appointment-status="arrived"]')).to_have_count(1)
        assert page.evaluate("window.reads") == 1


@pytest.mark.parametrize("gesture", ["outside", "second-button"])
def test_live_press_cancel_makes_up_two_polls_once(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    gesture: str,
) -> None:
    page = reception_page
    day = reception_world.seed_day().day
    _DESK.get().enter_context(desk_day(day))
    open_live_agenda(page, renewal_base_url, reception_world.staff, day)
    button = page.locator('button[value="arrive"]').first
    button.hover()
    page.mouse.down()
    try:
        if gesture == "outside":
            page.mouse.move(-5, -5)
            button.hover()
        else:
            page.mouse.down(button="right")
            page.mouse.up(button="right")
        assert evaluate_js(
            page,
            """() => {
              const original = document.querySelector('#agenda-results');
              let requests = 0;
              document.addEventListener('htmx:beforeRequest', () => requests++);
              for (let i = 0; i < 2; i++) {
                document.body.dispatchEvent(new CustomEvent('rt:poll'));
                if (!original.isConnected) return false;
              }
              return original.isConnected && requests === 0;
            }""",
        )
        assert evaluate_js(
            page,
            """async () => {
              const original = document.querySelector('#agenda-results');
              let requests = 0;
              document.addEventListener('htmx:beforeRequest', () => requests++);
              const settled = new Promise(resolve =>
                document.addEventListener('htmx:afterSettle', resolve, {once: true}));
              window.dispatchEvent(new Event('blur'));
              await settled;
              return !original.isConnected && requests === 1;
            }""",
        )
        expect(button).to_be_visible()
    finally:
        page.mouse.move(0, 0)
        page.mouse.up()


@pytest.mark.parametrize("screen", ["agenda", "reception"])
@pytest.mark.parametrize("action", ["mouse", "touch", "space", "enter"])
def test_live_press_at_another_desks_arrival(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    screen: str,
    action: str,
) -> None:
    world = reception_world
    seeded = world.seed_day()
    _day(reception_page, seeded.day)
    browser = reception_page.context.browser
    assert browser is not None
    with browser.new_context(has_touch=True) as desk:
        page = desk.new_page()
        _sign_in_receptionist(page, renewal_base_url, world.staff)
        if screen == "agenda":
            agenda = open_live_agenda(page, renewal_base_url, world.staff, seeded.day)
            button = page.locator('button[value="arrive"]').first
        else:
            url = _url(renewal_base_url, world)
            goto_settled(page, url)
            with page.expect_response(
                lambda r: r.url == url and r.request.headers.get("hx-request") == "true"
            ):
                _day(page, seeded.day)
            button = page.locator(".reception-date button")
            expect(page.locator(".reception")).to_have_attribute(
                "data-realtime-state", "connected"
            )
        before = page.locator(".reception-ticket").count()
        hold_answer(page, action)
        _arrival(reception_page, seeded.by_physician[world.physicians[0]][1])
        if screen == "agenda" and action == "space":
            release_after_replacement(button)
            expect(page.locator('[data-appointment-status="arrived"]')).to_have_count(1)
            return
        press_once(button, action)
        if screen == "agenda":
            goto_settled(page, agenda)
            expect(page.locator('[data-appointment-status="arrived"]')).to_have_count(2)
        else:
            expect(page.locator(".reception-ticket")).to_have_count(before + 1)


def test_live_press_keeps_a_focused_arrival(
    reception_page: Page, reception_world: SliceWorld
) -> None:
    page = reception_page
    _day(page, reception_world.seed_day().day)
    button = page.locator(".reception-arrival button[type=submit]").first
    button.focus()
    page.evaluate("document.body.dispatchEvent(new CustomEvent('rt:poll'))")
    expect(page.locator("[data-reception-stale]")).to_be_visible()
    expect(button).to_be_focused()
    # Advance just the connected desk's clock, with no queue hint.
    page.add_init_script("""const interval = window.setInterval;
      window.setInterval = (fn, ms, ...args) => {
        if (ms === 30000 && fn.name === 'updateClock') window.tickDesk = fn;
        return interval(fn, ms, ...args);
      };""")
    _day(page, reception_world.seed_day().day)
    page.locator("details:has(input[name=minutes]) > summary").click()
    notice = page.locator("[data-reception-stale]")
    expect(notice).to_be_hidden()
    page.evaluate("window.tickDesk()")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text(gettext("This may be out of date"))
    expect(page.locator("input[name=minutes]").first).to_be_visible()


def test_reception_refetches_after_another_desk_registers_arrival(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    seeded = reception_world.seed_day()
    # The queue is live only on the desk's own day, so both desks open it.
    _day(reception_page, seeded.day)
    expect(reception_page.locator(".reception")).to_have_attribute(
        "data-realtime-state", "connected"
    )
    before = reception_page.locator(".reception-ticket").count()
    browser = reception_page.context.browser
    assert browser is not None
    context = browser.new_context(
        storage_state=reception_page.context.storage_state(), locale="pt-BR"
    )
    second = context.new_page()
    try:
        url = _url(renewal_base_url, reception_world)
        goto_settled(second, url)
        _day(second, seeded.day)
        with reception_page.expect_response(
            lambda response: (
                response.url == url
                and response.request.method == "POST"
                and response.request.headers.get("hx-request") == "true"
            )
        ):
            _arrival(second, seeded.by_physician[reception_world.physicians[0]][0])
            # The two seconds are the live update's, not the other desk's.
            expect(reception_page.locator(".reception-ticket")).to_have_count(
                before + 1, timeout=2000
            )
        edited = reception_page.locator("#reception-day")
        edited.fill("2040-01-02")
        edited.focus()
        reception_page.get_by_role(
            "heading", name=gettext("Reception Today"), exact=True
        ).click()
        expect(edited).not_to_be_focused()
        _day(second, seeded.day)
        _arrival(second, seeded.by_physician[reception_world.physicians[0]][1])
        expect(reception_page.locator("[data-reception-stale]")).to_be_visible(
            timeout=2000
        )
        expect(edited).to_have_value("2040-01-02")
        root = renewal_artifact_root / "reception"
        root.mkdir(mode=0o700, exist_ok=True)
        (root / "realtime.json").write_text(
            json.dumps(
                {
                    "trigger": "another desk registered arrival",
                    "observed": (
                        "queue hint refetched the board; a second hint "
                        "preserved an edited form and showed the stale notice"
                    ),
                    "timeout_ms": 2000,
                },
                indent=2,
            )
            + "\n"
        )
    finally:
        context.close()


def test_an_active_delay_leaves_the_other_desk_live(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    """A delay on show is no edit in progress: arrivals still reach every desk."""
    seeded = reception_world.seed_day()
    browser = reception_page.context.browser
    assert browser is not None
    context = browser.new_context(
        storage_state=reception_page.context.storage_state(), locale="pt-BR"
    )
    second = context.new_page()
    url = _url(renewal_base_url, reception_world)
    try:
        goto_settled(second, url)
        _day(second, seeded.day)
        _broadcast_delay(second, 10)
        goto_settled(reception_page, url)
        expect(reception_page.locator(".reception")).to_have_attribute(
            "data-realtime-state", "connected"
        )
        tickets = reception_page.locator(".reception-ticket")
        before = tickets.count()
        _arrival(second, seeded.by_physician[reception_world.physicians[0]][0])
        expect(tickets).to_have_count(before + 1, timeout=2000)
        expect(reception_page.locator("[data-reception-stale]")).to_be_hidden()
        root = renewal_artifact_root / "reception"
        root.mkdir(mode=0o700, exist_ok=True)
        full_page_screenshot(reception_page, root / "active-delay-live.png")
    finally:
        _broadcast_delay(second, 0)
        context.close()


def test_a_refused_arrival_keeps_its_message_on_a_live_board(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
) -> None:
    """Two desks press the same arrival; the refused one goes on receiving others."""
    seeded = reception_world.seed_day()
    taken, later = seeded.by_physician[reception_world.physicians[0]][:2]
    browser = reception_page.context.browser
    assert browser is not None
    context = browser.new_context(
        storage_state=reception_page.context.storage_state(), locale="pt-BR"
    )
    second = context.new_page()
    try:
        for desk in (reception_page, second):
            goto_settled(desk, _url(renewal_base_url, reception_world))
            _day(desk, seeded.day)
        # A focused button is a form in use, so this desk keeps the row on offer.
        reception_page.locator(
            f".reception-arrival form:has(input[value='{taken}']) button"
        ).focus()
        _arrival(second, taken)
        expect(reception_page.locator("[data-reception-stale]")).to_be_visible()
        with expect_document(reception_page):
            reception_page.keyboard.press("Enter")
        refusal = reception_page.locator("[data-focus-error]")
        expect(refusal).to_be_focused()
        expect(reception_page.locator(".reception")).to_have_attribute(
            "data-realtime-state", "connected"
        )
        tickets = reception_page.locator(".reception-ticket")
        before = tickets.count()
        _arrival(second, later)
        expect(tickets).to_have_count(before + 1, timeout=2000)
        expect(refusal).to_be_visible()
        expect(refusal).to_be_focused()
        expect(reception_page.locator("[data-reception-stale]")).to_be_hidden()
    finally:
        context.close()


def test_older_calls_open_from_a_link_that_leaves_the_desk_live(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
) -> None:
    page, world = reception_page, reception_world
    own_room = "Sala sintetica de chamadas"
    _add_room(world, own_room, 4)
    seeded = world.seed_day()
    *visits, later = seeded.by_physician[world.physicians[2]][:5]
    page.set_viewport_size({"width": 1440, "height": 900})
    _open_board(page, _url(renewal_base_url, world))
    _day(page, seeded.day)
    for unit, visit in enumerate(visits, start=1):
        _arrival(page, visit)
        _call(page, page.locator(".reception-call").last, own_room, unit)
    calls = page.locator(".reception-queue-row:not(:has(form))")
    total = calls.count()
    assert total >= len(visits)

    def shown() -> list[bool]:
        return [call.is_visible() for call in calls.all()]

    # The latest three, the last call first; the rest is there, behind the link.
    assert shown() == [True] * 3 + [False] * (total - 3)
    expect(calls.first).to_contain_text(own_room)
    expect(page.locator("details[open]")).to_have_count(0)
    page.locator(".older-open").click()
    assert all(shown())

    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        storage_state=page.context.storage_state(), locale="pt-BR"
    )
    second = context.new_page()
    try:
        _open_board(second, _url(renewal_base_url, world))
        _day(second, seeded.day)
        tickets = page.locator(".reception-ticket")
        before = tickets.count()
        _arrival(second, later)
        expect(tickets).to_have_count(before + 1, timeout=2000)
        assert all(shown())
        expect(page.locator("[data-reception-stale]")).to_be_hidden()
    finally:
        context.close()
    page.locator(".older-close").click()
    assert shown() == [True] * 3 + [False] * (total - 3)
    # A phone has one link for the whole rest of the queue, at its top.
    page.set_viewport_size(PHONES[0])
    expect(page.locator(".queue-open")).to_be_visible()
    expect(page.locator(".older-open")).to_be_hidden()


@pytest.mark.parametrize(
    "configuration",
    [
        (width, theme, density)
        for width in (1280, 640, 375, 320)
        for theme, density in (("light", "comfortable"), ("dark", "compact"))
    ],
)
def test_reception_reflows_and_is_accessible(
    reception_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    configuration: tuple[int, str, str],
    reception_review_day: str,
) -> None:
    width, theme, density = configuration
    reception_page.emulate_media(reduced_motion="reduce")
    root = renewal_artifact_root / "reception"
    root.mkdir(mode=0o700, exist_ok=True)
    reception_url = reception_page.url
    _set_preferences(reception_page, renewal_base_url, theme, density)
    goto_settled(reception_page, reception_url)
    _day(reception_page, reception_review_day)
    assert_reflows(reception_page)
    expect(reception_page.locator("[data-work-start]")).to_have_count(1)
    primary = reception_page.locator("main button:not(.button--secondary)")
    expect(primary).to_have_count(1)
    expect(primary).to_have_accessible_name(gettext("Register arrival"))
    reception_page.set_viewport_size({"width": width, "height": 900})
    assert evaluate_js(reception_page, NO_OVERFLOW)
    assert evaluate_js(
        reception_page,
        "matchMedia('(prefers-reduced-motion: reduce)').matches",
    )
    name = f"today-{width}-{theme}-{density}"
    full_page_screenshot(reception_page, root / f"{name}.png")
    reception_page.screenshot(path=str(root / f"{name}-top.png"))
    evaluate_js(
        reception_page, "document.getElementById('queue-title').scrollIntoView()"
    )
    expect(reception_page.locator("#queue-title")).to_be_in_viewport()
    reception_page.screenshot(path=str(root / f"{name}-queue.png"))
    evaluate_js(
        reception_page, "document.getElementById('rooms-title').scrollIntoView()"
    )
    expect(reception_page.locator("#rooms-title")).to_be_in_viewport()
    reception_page.screenshot(path=str(root / f"{name}-rooms.png"))
    reception_page.get_by_role("contentinfo").scroll_into_view_if_needed()
    reception_page.screenshot(path=str(root / f"{name}-end.png"))
    _axe(reception_page, renewal_base_url, root / f"axe-{name}.json")
    assert_work_starts(reception_page)


def test_titles_start_near_the_top_while_live_updates_run(
    reception_page: Page,
    renewal_base_url: str,
    reception_world: SliceWorld,
) -> None:
    """The agenda's warning stands above its title, so this needs a live connection."""
    reception = _url(renewal_base_url, reception_world)
    agenda = reception.replace("/reception/", "/agenda/")
    for url, shell in ((reception, ".reception"), (agenda, "#agenda-shell")):
        goto_settled(reception_page, url)
        for width in (1440, 1280, 1024):
            reception_page.set_viewport_size({"width": width, "height": 900})
            expect(reception_page.locator(shell)).to_have_attribute(
                "data-realtime-state", "connected"
            )
            warning = reception_page.locator("[data-realtime-unavailable]")
            expect(warning).to_be_hidden()
            title = reception_page.locator("main h1").bounding_box()
            assert title is not None
            assert title["y"] <= MAX_TITLE_TOP_PX, (shell, width, title)


def test_enlarged_text_keeps_the_words_of_the_page_head_whole(
    reception_page: Page,
    renewal_base_url: str,
    reception_world: SliceWorld,
) -> None:
    goto_settled(reception_page, _url(renewal_base_url, reception_world))
    head = reception_page.locator(".reception-header")
    evaluate_js(reception_page, ENLARGE_JS, {"fontSize": "200%"})
    for width in (320, 375, 390, 768):
        reception_page.set_viewport_size({"width": width, "height": 900})
        assert evaluate_js(reception_page, NO_OVERFLOW)
        assert evaluate_js(head, CUT_WORDS_JS) == [], width


def test_css_zoom_keeps_the_queue_and_the_rooms_apart(
    reception_page: Page,
    renewal_artifact_root: Path,
    reception_world: SliceWorld,
) -> None:
    """At the frozen suites' CSS zoom the media queries still see a wide window."""
    seeded = reception_world.seed_day()
    root = renewal_artifact_root / "reception"
    root.mkdir(mode=0o700, exist_ok=True)
    reception_page.set_viewport_size({"width": 1280, "height": 900})
    _day(reception_page, seeded.day)
    _arrival(reception_page, seeded.by_physician[reception_world.physicians[0]][0])
    expect(reception_page.locator(".reception-call").first).to_be_visible()
    # At the normal size the rooms stand beside the arrivals.
    main = reception_page.locator(".reception-main").bounding_box()
    rooms = reception_page.locator(".reception-rooms").bounding_box()
    assert main is not None
    assert rooms is not None
    assert rooms["x"] >= main["x"] + main["width"]
    assert evaluate_js(reception_page, SPILLS_JS) == []

    evaluate_js(reception_page, "() => { document.documentElement.style.zoom = '2'; }")
    assert evaluate_js(reception_page, NO_OVERFLOW)
    assert evaluate_js(reception_page, SPILLS_JS) == []
    reception_page.locator(".reception-call").first.scroll_into_view_if_needed()
    reception_page.screenshot(path=str(root / "css-zoom-2-queue.png"))


def test_native_forms_work_without_javascript(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    browser = reception_page.context.browser
    assert browser is not None
    context = browser.new_context(
        storage_state=reception_page.context.storage_state(),
        locale="pt-BR",
        java_script_enabled=False,
    )
    page = context.new_page()
    try:
        goto_settled(page, _url(renewal_base_url, reception_world))
        room = page.locator(".reception-room").filter(
            has=page.get_by_role(
                "heading", name="Sala sintetica de apoio · 1", exact=True
            )
        )
        room.locator("select[name=state]").select_option("cleaning")
        click_to_navigate(
            room.get_by_role("button", name=gettext("Update room"), exact=True)
        )
        expect(room.locator("select[name=state]")).to_have_value("cleaning")
        room.locator("select[name=state]").select_option("available")
        click_to_navigate(
            room.get_by_role("button", name=gettext("Update room"), exact=True)
        )
        expect(room.locator("select[name=state]")).to_have_value("available")
        root = renewal_artifact_root / "reception"
        root.mkdir(mode=0o700, exist_ok=True)
        full_page_screenshot(page, root / "native-no-javascript.png")
    finally:
        context.close()


def test_offline_actions_never_claim_success(
    reception_page: Page,
    reception_world: SliceWorld,
    renewal_base_url: str,
    renewal_artifact_root: Path,
) -> None:
    context = reception_page.context
    try:
        context.set_offline(True)
        expect(reception_page.locator("[data-reception-offline]")).to_be_visible()
        reception_page.get_by_role(
            "button", name=gettext("Open day"), exact=True
        ).click()
        expect(reception_page.locator("[data-reception-saving]")).to_be_hidden()
        root = renewal_artifact_root / "reception"
        root.mkdir(mode=0o700, exist_ok=True)
        full_page_screenshot(reception_page, root / "offline.png")
    finally:
        context.set_offline(False)
    goto_settled(reception_page, _url(renewal_base_url, reception_world))
    expect(reception_page.locator("[data-reception-offline]")).to_be_hidden()
