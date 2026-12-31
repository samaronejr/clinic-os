"""Real capture and source-linked review, including the local review QA video."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import subprocess
import sys
from base64 import b64encode
from hashlib import sha256
from typing import TYPE_CHECKING, Final, Literal
from urllib.parse import urljoin
from uuid import uuid4

import pytest
from django.utils.translation import gettext
from playwright.sync_api import expect

from renewal.browser._first_viewport import (
    PHONE,
    assert_seen,
    assert_work_starts,
    read_seen,
)
from renewal.browser._fixture_secrets import fixture_dsn, lock_dsn
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
    reload_settled,
)
from renewal.browser._page_wait import evaluate_js
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import (
    element_box,
    full_page_screenshot,
    grant_capture_audio,
)
from renewal.browser.test_availability import _sign_in_physician
from renewal.browser.test_encounter import (
    DESKS,
    ENDINGS,
    FIELDS,
    IN_USE_JS,
    LEADS_JS,
    MAX_TITLE_TOP_PX,
    ONLY_HERE,
    SOAP,
    TOOLS,
    TYPED_LINE_JS,
    TYPING,
    boxes,
    drop_saves,
    ending_button,
    expect_ended,
    held_key,
    open_agenda_encounter,
    save_words,
    seed,
    still_a_draft,
    version_state,
    visit_state,
    where_both_lie,
    without_scripts,
)
from renewal.browser.test_patient_workspace import _patient as seed_care_team_patient
from renewal.browser.test_workspace_navigation import (
    ENLARGE_JS,
    SOCIAL_NAME,
    open_hardest_patient,
)

# The budget of 320px, less a little room for the letters of another system.
WORK_STARTS_PX = 314

# Runs the whole stop/poll race inside the page, with no driver round trip
# inside the product's 5 s fetch deadline: the first status poll is held
# unsent, Stop is clicked from the page, its request goes through, and the
# poll is released the moment the panel reaches "done". window.__scribeRace
# .outcome resolves after the poll's handling, or rejects with the step that
# failed. Its deadline can only reject; success never waits on it.
RACE_STOP_AGAINST_HELD_POLL_JS: Final = """control => {
  const panel = document.querySelector('[data-scribe-capture]');
  const realFetch = window.fetch;
  const phases = [];
  const record = {
    phaseAtStatus: null, statusState: null, step: 'waiting for a status poll',
  };
  let settled = false;
  let resolveOutcome;
  let rejectOutcome;
  const outcome = new Promise((resolve, reject) => {
    resolveOutcome = resolve;
    rejectOutcome = reject;
  });
  outcome.catch(() => {});
  const fail = reason => {
    if (settled) return;
    settled = true;
    rejectOutcome(new Error(reason + ' (step: ' + record.step + '; phases: ' +
      (phases.join(' > ') || 'none') + ')'));
  };
  const succeed = () => {
    if (settled) return;
    settled = true;
    resolveOutcome({...record, phases: [...phases], finalPhase: panel.dataset.phase});
  };
  setTimeout(() => fail('no outcome within 20 s'), 20000);
  let releaseStatus = null;
  new MutationObserver(() => {
    phases.push(panel.dataset.phase);
    if (!releaseStatus) return;
    if (panel.dataset.phase === 'done') {
      const release = releaseStatus;
      releaseStatus = null;
      release();
    } else if (panel.dataset.phase === 'recovery') {
      fail('capture entered recovery before the poll was released');
    }
  }).observe(panel, {attributes: true, attributeFilter: ['data-phase']});
  // A message task runs after every microtask queued before it.
  const afterContinuations = () => {
    const channel = new MessageChannel();
    channel.port1.onmessage = () => {
      channel.port1.close();
      succeed();
    };
    channel.port2.postMessage(null);
  };
  let statusTaken = false;
  let stopTaken = false;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : input.url;
    let action = null;
    if (url.endsWith(control) && init && typeof init.body === 'string') {
      try { action = JSON.parse(init.body).action; } catch (error) { action = null; }
    }
    if (action === 'status' && !statusTaken) {
      statusTaken = true;
      record.phaseAtStatus = panel.dataset.phase;
      if (record.phaseAtStatus !== 'recording') {
        fail('the held poll left in phase ' + record.phaseAtStatus);
      }
      const released = new Promise(resolve => { releaseStatus = resolve; });
      record.step = 'stopping with the poll held';
      Promise.resolve().then(() => {
        panel.querySelector('[data-capture-action="stop"]').click();
      });
      return released
        .then(() => {
          record.step = 'delivering the held poll';
          return realFetch.call(window, input, init);
        })
        .then(async response => {
          try {
            record.statusState = (await response.clone().json()).state;
          } catch (error) {
            fail("the held poll's body could not be read: " + error);
            throw error;
          }
          record.step = 'handling the held poll';
          const json = response.json.bind(response);
          response.json = () => {
            const parsed = json();
            parsed.then(afterContinuations, error => {
              fail('the product could not parse the held poll: ' + error);
            });
            return parsed;
          };
          return response;
        }, error => {
          fail('the held poll was not delivered: ' + error);
          throw error;
        });
    }
    if (action === 'stop' && !stopTaken) {
      stopTaken = true;
      record.step = 'applying the stop';
      return realFetch.call(window, input, init).catch(error => {
        fail('the stop request failed: ' + error);
        throw error;
      });
    }
    return realFetch.call(window, input, init);
  };
  window.__scribeRace = {outcome};
}"""

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from playwright.sync_api import (
        BrowserContext,
        Dialog,
        Page,
        Response,
        Route,
        ViewportSize,
    )


def fixture_command(
    staff: dict[str, str],
    values: Mapping[str, str],
) -> bytes:
    """Use the existing private owner channel, never a URL or artifact secret."""
    result = subprocess.run(
        [sys.executable, "-m", "ops.testing.scribe_fixture"],
        env={
            **os.environ,
            "APP_DATABASE_URL": fixture_dsn(),
            "LOCKS_DATABASE_URL": lock_dsn(),
            "DJANGO_SETTINGS_MODULE": "config.settings.base",
            "CLINIC_DATA_MODE": "synthetic",
            "SCRIBE_FIXTURE_ORGANIZATION": staff["organization"],
            "SCRIBE_FIXTURE_CLINIC": staff["clinic_a"],
            "SCRIBE_FIXTURE_PHYSICIAN": staff["physician_a_id"],
            **values,
        },
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0
    return result.stdout.strip()


def consent_to_capture(staff: dict[str, str], visit: dict[str, str]) -> None:
    """Record the consent and the disclosure for a visit that is already open."""
    steps = (
        (
            {
                "SCRIBE_FIXTURE_ENROLLMENT": visit["enrollment"],
                "SCRIBE_FIXTURE_ACCEPTED": "1",
            },
            b"SCRIBE_FIXTURE_READY",
        ),
        (
            {
                "SCRIBE_FIXTURE_ACTION": "disclosure",
                "SCRIBE_FIXTURE_APPOINTMENT": visit["appointment"],
                "SCRIBE_FIXTURE_AI_REFUSED": "0",
            },
            b"SCRIBE_FIXTURE_DISCLOSED",
        ),
    )
    for values, answer in steps:
        assert fixture_command(staff, values) == answer


def open_capture(
    page: Page,
    base: str,
    staff: dict[str, str],
    day: str,
    *,
    admission: Literal["allowed", "recording_refused", "ai_refused"] = "allowed",
) -> dict[str, str]:
    data = seed(staff, day)
    assert (
        fixture_command(
            staff,
            {
                "SCRIBE_FIXTURE_ENROLLMENT": data["enrollment"],
                "SCRIBE_FIXTURE_ACCEPTED": (
                    "0" if admission == "recording_refused" else "1"
                ),
            },
        )
        == b"SCRIBE_FIXTURE_READY"
    )
    _sign_in_physician(page, base, staff)
    goto_settled(
        page, f"{base}/scheduling/clinics/{staff['clinic_a']}/agenda/day/{day}/1/"
    )
    open_agenda_encounter(page)
    page.locator("#template-id").select_option(data["specialty"])
    click_to_navigate(page.locator('button[value="template"]'))
    expect(page.locator("#soap-form")).to_be_visible()
    assert (
        fixture_command(
            staff,
            {
                "SCRIBE_FIXTURE_ACTION": "disclosure",
                "SCRIBE_FIXTURE_APPOINTMENT": data["appointment"],
                "SCRIBE_FIXTURE_AI_REFUSED": "1" if admission == "ai_refused" else "0",
            },
        )
        == b"SCRIBE_FIXTURE_DISCLOSED"
    )
    reload_settled(page)
    return data


@pytest.fixture
def capture_page(renewal_page: Page) -> Iterator[Page]:
    """Keep init scripts and capture custody isolated between journeys."""
    page = renewal_page.context.new_page()
    yield page
    page.close()


@pytest.fixture
def outage_page(
    renewal_page: Page,
    renewal_artifact_root: Path,
    renewal_base_url: str,
) -> Iterator[Page]:
    """Record the requested local demo without imposing a CI video dependency."""
    browser = renewal_page.context.browser
    assert browser is not None
    video = os.environ.get("SCRIBE_QA_VIDEO") == "1"
    context = browser.new_context(
        viewport={"width": 375, "height": 1000},
        record_video_dir=str(renewal_artifact_root / "video") if video else None,
    )
    grant_capture_audio(context, renewal_base_url)
    page = context.new_page()
    page.set_default_timeout(20_000)
    yield page
    recording = page.video
    context.close()
    if video:
        assert recording is not None
        recording.save_as(str(renewal_artifact_root / "offline.webm"))


def supported(page: Page) -> bool:
    """Check the actual encoder rather than claiming every engine can record."""
    return bool(
        page.evaluate(
            """() => Boolean(window.MediaRecorder &&
          ['audio/webm;codecs=opus','audio/ogg;codecs=opus']
            .some(codec => MediaRecorder.isTypeSupported(codec)))"""
        )
    )


def inspect_capture(page: Page, staff: dict[str, str]) -> dict[str, object]:
    identifier = page.locator("[data-capture-form] [name=session_id]").input_value()
    result: object = json.loads(
        fixture_command(
            staff,
            {
                "SCRIBE_FIXTURE_ACTION": "inspect",
                "SCRIBE_FIXTURE_SESSION": identifier,
            },
        )
    )
    assert isinstance(result, dict)
    return result


def save_manual_note(page: Page) -> None:
    """Prove declined capture still leaves a real acknowledged clinical save."""
    note = "SINTETICO-40: atendimento registrado manualmente."
    with page.expect_response(
        lambda response: (
            "autosave" in response.url and response.request.method == "POST"
        ),
    ) as saved:
        page.locator("#id_subjective").fill(note)
    assert saved.value.status == 200
    reload_settled(page)
    expect(page.locator("#id_subjective")).to_have_value(note)


def fake_microphone(page: Page, *, declined: bool = False) -> None:
    """Replace hardware only; the real browser encoder and HTTP stack still run."""
    assert os.environ.get("CLINIC_BROWSER_FAKE_MEDIA") == "1"
    browser = page.context.browser
    assert browser is not None
    native = browser.browser_type.name in {"chromium", "firefox"}
    page.add_init_script(
        """(() => {
          window.__scribeOpens = 0;
          window.__scribeStops = 0;
          const nativeGetUserMedia = navigator.mediaDevices.getUserMedia
            .bind(navigator.mediaDevices);
          Object.defineProperty(navigator, 'mediaDevices', {configurable: true,value: {
            enumerateDevices: async () => [{
              kind:'audioinput', deviceId:'synthetic-input',
              label:'Synthetic microphone'
            }],
            getUserMedia: async () => {
              window.__scribeOpens += 1;
              if (DECLINED || !NATIVE) {
                throw new DOMException('Synthetic refusal','NotAllowedError');
              }
              const stream = await nativeGetUserMedia({audio:true});
              const track = stream.getAudioTracks()[0];
              const stop = track.stop.bind(track);
              track.stop = () => {
                window.__scribeStops += 1;
                stop();
              };
              return stream;
            }
          }});
        })();""".replace("DECLINED", "true" if declined else "false").replace(
            "NATIVE", "true" if native else "false"
        )
    )


def test_capture_upload_pause_resume_and_stop(
    capture_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-20")
    panel = page.locator("[data-scribe-capture]")
    expect(panel).to_have_attribute("data-phase", "idle")
    page.locator('[data-capture-action="start"]').click()
    if supported(page):
        expect(panel).to_have_attribute("data-phase", "recording")
        expect(panel).to_have_attribute(
            "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
        )
        page.locator('[data-capture-action="pause"]').click()
        expect(panel).to_have_attribute("data-phase", "paused")
        page.locator('[data-capture-action="resume"]').click()
        expect(panel).to_have_attribute("data-phase", "recording")
        page.locator('[data-capture-action="stop"]').click()
        expect(panel).to_have_attribute("data-phase", "done")
    else:
        expect(panel).to_have_attribute("data-state", "disabled")
        expect(page.locator("#soap-form")).to_be_visible()
    for width, theme in (
        (1280, "light"),
        (375, "light"),
        (1280, "dark"),
        (375, "dark"),
    ):
        page.set_viewport_size({"width": width, "height": 1000})
        page.evaluate(
            """async theme => {
              document.documentElement.dataset.theme = theme;
              const running = () => document.getAnimations().filter(animation =>
                animation.playState === 'running' &&
                animation.effect.getComputedTiming().endTime !== Infinity);
              let animations = running();
              while (animations.length) {
                await Promise.allSettled(
                  animations.map(animation => animation.finished));
                animations = running();
              }
            }""",
            theme,
        )
        panel.scroll_into_view_if_needed()
        page.screenshot(path=str(renewal_artifact_root / f"scribe-{width}-{theme}.png"))
        check_page(
            page,
            base_url=renewal_base_url,
            artifact_root=renewal_artifact_root,
            state=f"scribe-{width}-{theme}",
        )


def assert_short_buttons_keep_the_name(page: Page) -> None:
    """On a phone the bar's buttons show one word each and are called by all of it."""
    page.set_viewport_size(PHONE)
    for words in ("Book for %(name)s", "Contacts for %(name)s", "Access for %(name)s"):
        label = gettext(words) % {"name": SOCIAL_NAME.split()[0]}
        first, rest = label.split(maxsplit=1)
        button = page.get_by_role("button", name=label, exact=True)
        assert_seen(button, first)
        box = element_box(button)
        assert read_seen(button, rest)[0]["top"] >= box["y"] + box["height"] - 1, label


def test_the_note_opens_first_and_its_state_shows_beside_a_recording(
    capture_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    """For the patient whose names, allergies and open visit take the most room."""
    page, base = capture_page, renewal_base_url
    fake_microphone(page)
    there, visit = open_hardest_patient(
        page, base, availability_staff, "2036-07-12", social=True
    )
    consent_to_capture(there, visit)
    goto_settled(page, f"{base}/ehr/clinics/{there['clinic_a']}/encounter/")
    expect(page.locator("[data-work-start] #id_subjective")).to_have_count(1)
    assert_work_starts(page, WORK_STARTS_PX)
    assert_short_buttons_keep_the_name(page)
    for size in DESKS:
        page.set_viewport_size(size)
        (title,) = boxes(page, "#encounter-title")
        assert title["top"] <= MAX_TITLE_TOP_PX, (size, title)
    # The page head leads to the panel: beside the note, or right after it.
    panel = page.locator("[data-scribe-capture]")
    link = page.get_by_role("link", name=gettext("Consultation audio"), exact=True)
    for window in ("desk", "phone"):
        page.set_viewport_size(TYPING[window])
        page.evaluate("() => scrollTo(0, 0)")
        assert_seen(link)
        link.click()
        assert_seen(page.locator("#scribe-title"))
    if not supported(page):
        return
    page.locator('[data-capture-action="start"]').click()
    expect(panel).to_have_attribute("data-phase", "recording")
    for window, size in TYPING.items():
        page.set_viewport_size(size)
        page.locator("#id_assessment").focus()
        page.keyboard.press("Tab")
        page.keyboard.type("Conduta. ")
        assert_seen(page.locator("[data-capture-indicator] a"))
        assert_seen(page.locator("#save-state"))
        in_use = evaluate_js(page, IN_USE_JS)
        assert in_use["id"] == "id_plan"
        assert not in_use["covered"], (window, in_use)
    # What broke off is settled before anything is written.
    reload_settled(page)
    expect(panel).to_have_attribute("data-phase", "recovery")
    expect(page.locator("[data-work-start] #scribe-capture")).to_have_count(1)
    recovery, note = boxes(page, "#scribe-capture", "#id_subjective")
    assert recovery["bottom"] <= note["top"], (recovery, note)
    page.locator('[data-capture-action="stop"]').click()
    expect(panel).to_have_attribute("data-phase", "done")


@contextlib.contextmanager
def own_context(page: Page, base: str) -> Iterator[BrowserContext]:
    """The same session without a service worker, which hides requests in WebKit."""
    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        service_workers="block",
        storage_state=page.context.storage_state(),
    )
    try:
        grant_capture_audio(context, base)
        yield context
    finally:
        context.close()


def test_the_note_opens_first_without_the_typeface(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """For the widest patient, in the wider letters shown until the typeface arrives."""
    there, visit = open_hardest_patient(
        capture_page, renewal_base_url, availability_staff, "2036-07-15", social=True
    )
    consent_to_capture(there, visit)
    # A new context, because an engine may keep a typeface across a reload.
    with own_context(capture_page, renewal_base_url) as context:
        context.route("**/*.woff2*", lambda route: route.abort())
        page = context.new_page()
        goto_settled(page, capture_page.url)
        faces = "() => [...document.fonts].filter((face) => face.status === 'loaded')"
        assert evaluate_js(page, f"{faces}.length") == 0
        assert_work_starts(page, WORK_STARTS_PX)
        assert_short_buttons_keep_the_name(page)


# 320px at a zoom of 400%, a phone with its keyboard open, and large text.
CONSTRAINED: dict[str, tuple[ViewportSize, dict[str, str]]] = {
    "320x225": ({"width": 320, "height": 225}, {}),
    "320x256": ({"width": 320, "height": 256}, {}),
    "390x480": ({"width": 390, "height": 480}, {}),
    "phone, text 200%": ({"width": 390, "height": 844}, {"fontSize": "200%"}),
    "desk, text 200%": ({"width": 1280, "height": 900}, {"fontSize": "200%"}),
    "desk, zoom 200%": ({"width": 1280, "height": 900}, {"zoom": "2"}),
}


@pytest.mark.parametrize("mode", ["conflict", "recording"])
def test_the_line_someone_types_on_and_the_state_stay_in_sight(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    mode: str,
) -> None:
    """For the widest patient: the first line of each field, and as it grows."""
    day = f"2036-07-{17 + ['conflict', 'recording'].index(mode)}"
    there, visit = open_hardest_patient(
        capture_page, renewal_base_url, availability_staff, day, social=True
    )
    consent_to_capture(there, visit)
    covered: list[object] = []
    with own_context(capture_page, renewal_base_url) as context:
        page = context.new_page()
        fake_microphone(page)
        goto_settled(page, capture_page.url)
        if mode == "conflict":
            drop_saves(page, "conflict")
        if mode == "recording":
            if not supported(page):
                return
            page.locator('[data-capture-action="start"]').click()
            panel = page.locator("[data-scribe-capture]")
            expect(panel).to_have_attribute("data-phase", "recording")
        for window, (size, style) in CONSTRAINED.items():
            page.set_viewport_size(size)
            evaluate_js(page, ENLARGE_JS, style)
            for field in FIELDS:
                page.locator(f"#id_{field}").fill("")
                page.locator(f"#id_{field}").focus()
                for line in range(1, 9):
                    page.keyboard.type("Linha" if line == 1 else "\nLinha")
                    seen = evaluate_js(page, TYPED_LINE_JS)
                    if seen != {"line": [], "state": []}:
                        covered.append((window, field, line, seen))
        if mode == "recording":
            # Its text is saved, so the browser has nothing to ask before a reload.
            asked: list[Dialog] = []
            page.on("dialog", lambda question: asked.extend([question]))
            expect(page.locator("#save-state")).to_have_attribute("data-state", "saved")
            reload_settled(page)
            assert asked == []
    assert covered == []


@pytest.mark.parametrize("scripts", [True, False], ids=["scripts", "no-scripts"])
def test_every_tool_of_the_note_opens(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    scripts: bool,
) -> None:
    """For a physician who may also open the record, by a real press of each control."""
    day = "2036-07-13" if scripts else "2036-07-14"
    data = seed_care_team_patient(availability_staff, day)
    clinic = availability_staff["clinic_a"]
    agenda = f"{renewal_base_url}/scheduling/clinics/{clinic}/agenda/day/{day}/1/"
    _sign_in_physician(capture_page, renewal_base_url, availability_staff)
    goto_settled(capture_page, agenda)
    open_agenda_encounter(capture_page)
    capture_page.locator("#template-id").select_option(data["specialty"])
    click_to_navigate(capture_page.locator('button[value="template"]'))
    url = f"{renewal_base_url}/ehr/clinics/{clinic}/encounter/"
    record = {"Open longitudinal record": r"/ehr/clinics/[^/]+/patient-workspace/$"}
    with contextlib.ExitStack() as stack:
        page = capture_page
        if not scripts:
            page = stack.enter_context(without_scripts(capture_page.context, url))
        for name, target in {**record, **TOOLS}.items():
            goto_settled(page, url)
            role: Literal["link", "button"] = (
                "link" if name == "Teleconsultation" else "button"
            )
            tool = page.get_by_role("main").get_by_role(
                role, name=gettext(name), exact=True
            )
            leads = tool.evaluate(LEADS_JS)
            assert re.search(target, leads), (name, leads)
            answer = click_to_navigate(tool)
            assert answer is not None
            assert answer.ok, (name, answer.status)
            assert page.url != url, name


def test_three_minute_capture_is_contiguous_and_meets_ingest_target(
    capture_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-21")
    if not supported(page):
        page.locator('[data-capture-action="start"]').click()
        expect(page.locator("[data-scribe-capture]")).to_have_attribute(
            "data-state", "disabled"
        )
        save_manual_note(page)
        return
    responses: list[Response] = []
    page.on(
        "response",
        lambda response: (
            responses.append(response)
            if response.url.endswith("/scribe/chunk/")
            else None
        ),
    )
    page.evaluate("""() => {
      const panel = document.querySelector('[data-scribe-capture]');
      window.__scribeNinety = new Promise((resolve, reject) => {
        const signal = AbortSignal.timeout(240000);
        signal.addEventListener('abort',
          () => reject(new Error('capture_count_timeout')), {once:true});
        panel.addEventListener('scribe:state', event => {
          if (event.detail.received >= 90) resolve();
        });
      });
    }""")
    page.locator('[data-capture-action="start"]').click()
    expect(page.locator("[data-scribe-capture]")).to_have_attribute(
        "data-phase", "recording"
    )
    with page.expect_response(
        lambda response: (
            "autosave" in response.url and response.request.method == "POST"
        ),
    ) as manual:
        page.locator("#id_objective").fill(
            "SINTETICO-40: registro manual durante a captura."
        )
    assert manual.value.status == 200
    page.evaluate("() => window.__scribeNinety")
    assert [response.json()["ack"] for response in responses[:90]] == ["received"] * 90
    sequences = []
    for response in responses[:90]:
        payload = response.request.post_data_json
        assert isinstance(payload, dict)
        sequences.append(payload["seq"])
    assert sequences == list(range(90))
    durations = sorted(
        response.request.timing["responseEnd"] - response.request.timing["requestStart"]
        for response in responses[:90]
    )
    p95 = durations[math.ceil(0.95 * len(durations)) - 1]
    assert 0 <= p95 <= 3000
    page.locator('[data-capture-action="stop"]').click()
    expect(page.locator("[data-scribe-capture]")).to_have_attribute(
        "data-phase", "done"
    )
    metadata = inspect_capture(page, availability_staff)
    assert metadata["original_expiry_verified"] is True
    assert metadata["epochs"] == [
        {"number": 1, "closed": True, "gaps": {"microphone": []}}
    ]
    (renewal_artifact_root / "three-minute.json").write_text(
        json.dumps(
            {
                "level": "L1",
                "hardware": "synthetic",
                "confirmed_slices": 90,
                "ingest_p95_ms": p95,
                "metadata": metadata,
            },
            sort_keys=True,
        )
        + "\n"
    )


def test_seventy_second_outage_pauses_drops_expired_audio_and_records_gaps(
    outage_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = outage_page
    page.clock.install()
    fake_microphone(page)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-22")
    page.locator('[data-capture-action="start"]').click()
    panel = page.locator("[data-scribe-capture]")
    if not supported(page):
        expect(panel).to_have_attribute("data-state", "disabled")
        save_manual_note(page)
        return
    expect(panel).to_have_attribute(
        "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
    )
    page.evaluate("""() => {
      const panel = document.querySelector('[data-scribe-capture]');
      window.__scribeMaximumBuffer = 0;
      panel.addEventListener('scribe:state', event => {
          window.__scribeMaximumBuffer = Math.max(window.__scribeMaximumBuffer,
            Number(event.target.dataset.bufferedMs));
        });
      window.__scribeOfflineBuffer = new Promise(resolve => {
        const buffered = event => {
          if (!navigator.onLine && event.detail.pending > 0) {
            panel.removeEventListener('scribe:state', buffered);
            resolve();
          }
        };
        panel.addEventListener('scribe:state', buffered);
      });
      window.__scribeOfflinePause = new Promise(resolve => {
        const paused = event => {
          if (event.detail.phase === 'offline' && event.detail.lost > 0) {
            panel.removeEventListener('scribe:state', paused);
            resolve();
          }
        };
        panel.addEventListener('scribe:state', paused);
      });
    }""")
    page.context.set_offline(True)
    evaluate_js(page, "() => window.__scribeOfflineBuffer", timeout=20_000)
    # Advance the application's actual deadline clock, not an auxiliary encoder
    # whose elapsed wall time is quantized differently by each browser.
    page.clock.fast_forward(70_000)
    evaluate_js(page, "() => window.__scribeOfflinePause", timeout=20_000)
    expect(panel).to_have_attribute("data-phase", "offline")
    assert 0 < page.evaluate("() => window.__scribeMaximumBuffer") <= 60000
    assert page.evaluate("() => window.__scribeStops") >= 1
    page.screenshot(path=str(renewal_artifact_root / "offline-paused.png"))

    def pause_ack(response: Response) -> bool:
        if not response.url.endswith("/scribe/control/"):
            return False
        payload = response.request.post_data_json
        return (
            response.request.method == "POST"
            and isinstance(payload, dict)
            and payload.get("action") == "pause"
        )

    with page.expect_response(pause_ack) as paused:
        page.context.set_offline(False)
    assert paused.value.status == 200
    pause_payload = paused.value.request.post_data_json
    assert isinstance(pause_payload, dict)
    last_seq = pause_payload["last_seq"]
    assert isinstance(last_seq, int)
    expect(page.locator('[data-capture-action="resume"]')).to_be_enabled(timeout=20000)
    metadata = inspect_capture(page, availability_staff)
    assert metadata["original_expiry_verified"] is True
    epochs = metadata["epochs"]
    assert isinstance(epochs, list)
    sequences = metadata["sequences"]
    assert isinstance(sequences, list)
    assert sequences
    acknowledged = [
        seq for number, seq, state in sequences if state in {"buffered", "accepted"}
    ]
    assert acknowledged
    assert acknowledged == list(range(acknowledged[-1] + 1))
    first_missing = acknowledged[-1] + 1
    assert last_seq >= first_missing
    assert epochs == [
        {
            "number": 1,
            "closed": True,
            "gaps": {"microphone": [[first_missing, last_seq]]},
        }
    ]
    assert int(panel.get_attribute("data-lost") or "0") > 0
    page.locator('[data-capture-action="stop"]').click()
    expect(panel).to_have_attribute("data-phase", "done")
    (renewal_artifact_root / "offline.json").write_text(
        json.dumps(
            {
                "level": "L1",
                "hardware": "synthetic",
                "clock_advance_ms": 70_000,
                "gap_first_seq": first_missing,
                "gap_last_seq": last_seq,
                "metadata": metadata,
            },
            sort_keys=True,
        )
        + "\n"
    )


def test_declined_microphone_keeps_manual_clinical_save(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page, declined=True)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-23")
    page.locator('[data-capture-action="start"]').click()
    panel = page.locator("[data-scribe-capture]")
    expect(panel).to_have_attribute(
        "data-state", "permission-denied" if supported(page) else "disabled"
    )
    if supported(page):
        assert inspect_capture(page, availability_staff)["chunks"] == 0
    save_manual_note(page)


@pytest.mark.parametrize("journey", ["happy", "late", "native", "foreign"])
def test_encounter_ai_review(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    journey: str,
) -> None:
    """Run note review in the existing capture suite on all three engines."""
    from renewal.browser.scribe_review_journeys import (  # noqa: PLC0415
        foreign_review,
        happy_review,
        late_review,
        native_review,
    )

    browser = renewal_page.context.browser
    assert browser is not None
    video = journey == "happy"
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 1280, "height": 1000},
        record_video_dir=str(renewal_artifact_root / "review-video") if video else None,
    )
    page = context.new_page()
    page.set_default_timeout(20_000)
    try:
        {
            "happy": happy_review,
            "late": late_review,
            "native": native_review,
            "foreign": foreign_review,
        }[journey](page, renewal_base_url, renewal_artifact_root, availability_staff)
    finally:
        recording = page.video
        context.close()
        if video:
            assert recording is not None
            recording.save_as(str(renewal_artifact_root / "review.webm"))


def test_suspended_meter_does_not_block_capture_or_manual_care(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    renewal_artifact_root: Path,
) -> None:
    page = capture_page
    fake_microphone(page)
    page.add_init_script("""(() => {
      const Native = window.AudioContext;
      window.AudioContext = new Proxy(Native,{construct(target,args) {
        const context = Reflect.construct(target,args);
        context.suspend();
        context.resume = () => new Promise(() => {});
        return context;
      }});
    })();""")
    open_capture(page, renewal_base_url, availability_staff, "2036-04-29")
    page.locator('[data-capture-action="start"]').click()
    if not supported(page):
        save_manual_note(page)
        return
    panel = page.locator("[data-scribe-capture]")
    expect(panel).to_have_attribute("data-phase", "recording")
    expect(panel).to_have_attribute(
        "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
    )
    expect(page.locator("[data-capture-meter-unavailable]")).to_be_visible()
    page.screenshot(path=str(renewal_artifact_root / "meter-unavailable.png"))
    with page.expect_response(
        lambda response: (
            "autosave" in response.url and response.request.method == "POST"
        ),
    ) as manual:
        page.locator("#id_objective").fill("SINTETICO-40: cuidado sem medidor.")
    assert manual.value.status == 200
    page.locator('[data-capture-action="stop"]').click()
    expect(panel).to_have_attribute("data-phase", "done")


def test_recording_refusal_hides_capture_without_blocking_care(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page)
    open_capture(
        page,
        renewal_base_url,
        availability_staff,
        "2036-04-24",
        admission="recording_refused",
    )
    expect(page.locator("[data-scribe-capture]")).to_have_count(0)
    assert page.evaluate("() => window.__scribeOpens") == 0
    save_manual_note(page)


def test_ai_refusal_hides_capture_without_blocking_manual_care(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    # Given: recording was accepted, but this encounter records AI-use refusal.
    page = capture_page
    fake_microphone(page)
    # When: the clinician opens the disclosed encounter.
    open_capture(
        page,
        renewal_base_url,
        availability_staff,
        "2036-05-10",
        admission="ai_refused",
    )
    # Then: capture never opens the microphone, while manual care still saves.
    expect(page.locator("[data-scribe-capture]")).to_have_count(0)
    assert page.evaluate("() => window.__scribeOpens") == 0
    save_manual_note(page)


def test_live_press_recovery_dialog(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """Open the real decision dialog even on engines without an audio encoder."""
    page = capture_page
    open_capture(page, renewal_base_url, availability_staff, "2036-05-19")
    panel = page.locator("[data-scribe-capture]")
    form = panel.locator("[data-capture-form]")
    control = panel.get_attribute("data-control-url")
    assert control
    token = form.locator("[name=encounter_token]").input_value()
    headers = {
        "X-CSRFToken": form.locator("[name=csrfmiddlewaretoken]").input_value(),
        "Referer": page.url,
    }
    payload = {"encounter_token": token}
    for action in ("authorize", "start"):
        response = page.request.post(
            urljoin(renewal_base_url, control),
            data={**payload, "command_id": str(uuid4()), "action": action},
            headers=headers,
        )
        assert response.status == 200
        if action == "authorize":
            payload["session_id"] = response.json()["session_id"]
    reload_settled(page)
    expect(panel).to_have_attribute("data-phase", "recovery")
    dialog = page.locator("[data-capture-dialog]")
    page.locator(".patient-banner-close").click()
    expect(dialog).to_be_visible()
    dialog.locator('[data-capture-choice="keep"]').click()
    expect(dialog).to_be_hidden()
    expect(panel).to_have_attribute("data-phase", "recovery")
    panel.locator('[data-capture-action="cancel"]').click()
    dialog.locator('[data-capture-choice="cancel"]').click()
    expect(panel).to_have_attribute("data-phase", "done")


def test_patient_switch_requires_an_explicit_bound_audio_decision(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-25")
    page.locator('[data-capture-action="start"]').click()
    if not supported(page):
        save_manual_note(page)
        return
    panel = page.locator("[data-scribe-capture]")
    expect(panel).to_have_attribute(
        "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
    )
    identifier = page.locator("[data-capture-form] [name=session_id]").input_value()
    close = page.locator(".patient-banner-close")
    close.click()
    expect(page.locator("[data-capture-dialog]")).to_be_visible()
    page.locator('[data-capture-choice="keep"]').click()
    expect(panel).to_have_attribute("data-phase", "recording")
    close.click()
    expect(page.locator("[data-capture-dialog]")).to_be_visible()
    with expect_document(page):
        page.locator('[data-capture-choice="cancel"]').click()
    metadata: object = json.loads(
        fixture_command(
            availability_staff,
            {
                "SCRIBE_FIXTURE_ACTION": "inspect",
                "SCRIBE_FIXTURE_SESSION": identifier,
            },
        )
    )
    assert isinstance(metadata, dict)
    assert metadata["discarded"] is True
    assert metadata["retained_keys"] == 0
    data = seed(availability_staff, "2036-04-26")
    goto_settled(
        page,
        f"{renewal_base_url}/scheduling/clinics/"
        f"{availability_staff['clinic_a']}/agenda/day/2036-04-26/1/",
    )
    open_agenda_encounter(page)
    page.locator("#template-id").select_option(data["specialty"])
    click_to_navigate(page.locator('button[value="template"]'))
    expect(page.locator("[data-scribe-capture]")).to_have_count(0)
    save_manual_note(page)


@contextlib.contextmanager
def recorded_note(
    page: Page, base: str, staff: dict[str, str], day: str
) -> Iterator[tuple[Page, str]]:
    """A saved note whose visit may be recorded, where the test can hold requests."""
    open_capture(page, base, staff, day)
    with own_context(page, base) as context:
        recorded = context.new_page()
        fake_microphone(recorded)
        goto_settled(recorded, page.url)
        save_words(recorded, SOAP)
        version = recorded.locator("[data-version]").get_attribute("data-version")
        assert version is not None
        yield recorded, version


def recording_state(staff: dict[str, str], session: str) -> object:
    values = {"SCRIBE_FIXTURE_ACTION": "inspect", "SCRIBE_FIXTURE_SESSION": session}
    recording: object = json.loads(fixture_command(staff, values))
    assert isinstance(recording, dict)
    return recording["state"]


@pytest.mark.parametrize("words", ["saved", "refused"])
def test_an_ending_settles_the_recording_before_the_note(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    words: str,
) -> None:
    """Text that is not saved never lets an ending pass by the recording's question."""
    base, staff = renewal_base_url, availability_staff
    day = f"2036-08-0{1 + ['saved', 'refused'].index(words)}"
    with recorded_note(capture_page, base, staff, day) as (page, version):
        if not supported(page):
            return
        page.locator('[data-capture-action="start"]').click()
        panel = page.locator("[data-scribe-capture]")
        expect(panel).to_have_attribute("data-phase", "recording")
        session = page.locator("[data-capture-form] [name=session_id]").input_value()
        # The save button stays on the page meanwhile: the next one would break it off.
        page.locator("#id_objective").fill("Exame durante a gravação")
        status, save = page.locator("#save-state"), page.locator('button[value="save"]')
        save.click()
        expect(status).to_have_text(re.compile(r"revisão 3\)"))
        saved = {**SOAP, "objective": "Exame durante a gravação"}
        if words == "refused":
            drop_saves(page, "locked-by-other")
            with page.expect_response("**/ehr/autosave/"):
                save.click()
            expect(status).to_have_attribute("data-state", "locked-by-other")
        else:
            page.locator("#id_plan").fill(ONLY_HERE)
        audio = page.locator("[data-capture-dialog]")
        note = page.locator("#context-switch-dialog")
        for action in ENDINGS:
            ending_button(page, action).click()
            expect(audio).to_be_visible()
            audio.locator('[data-capture-choice="keep"]').click()
            expect(audio).to_be_hidden()
            expect(note).to_be_hidden()
            expect(panel).to_have_attribute("data-phase", "recording")
        ending_button(page, "finalize").focus()
        with held_key(page, "Enter") as repeat:
            repeat()
        expect(audio).to_be_visible()
        stop = audio.locator('[data-capture-choice="stop"]')
        if words == "refused":
            stop.focus()
            finalize = note.locator("[data-context-discard]")
            with held_key(page, "Enter") as repeat:
                # The recording has ended; only now the note asks about its own words.
                # The key is still down, and answers nothing.
                expect(finalize).to_be_visible()
                repeat()
            expect(finalize).to_be_visible()
            expect(panel).to_have_attribute("data-phase", "done")
            click_to_navigate(finalize)
            stored = (3, saved)
        else:
            # These words went out with the press, so there is no second question.
            expect(status).to_have_text(re.compile(r"revisão 4\)"))
            click_to_navigate(stop)
            stored = (4, {**saved, "plan": ONLY_HERE})
        expect_ended(page, staff, version, action="finalize", note=stored)
    assert recording_state(staff, session) == "stopped"


def test_closing_a_visit_settles_the_recording_and_asks_about_the_missing_note(
    capture_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    base, staff = renewal_base_url, availability_staff
    with recorded_note(capture_page, base, staff, "2036-08-09") as (page, _version):
        if not supported(page):
            return
        click_to_navigate(ending_button(page, "discard"))
        page.locator('[data-capture-action="start"]').click()
        panel = page.locator("[data-scribe-capture]")
        expect(panel).to_have_attribute("data-phase", "recording")
        session = page.locator("[data-capture-form] [name=session_id]").input_value()
        page.locator('button[value="close"]').click()
        audio = page.locator("[data-capture-dialog]")
        expect(audio).to_be_visible()
        audio.locator('[data-capture-choice="stop"]').click()
        closing = page.locator("#context-switch-dialog [data-context-discard]")
        expect(closing).to_be_visible()
        assert recording_state(staff, session) == "stopped"
        assert visit_state(staff, page) == "open"
        click_to_navigate(closing)
        assert visit_state(staff, page) == "closed"


def test_an_ending_taken_back_while_the_recording_stops_does_not_follow(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """The question stays open meanwhile, so nothing else is pressed, and Esc counts."""
    base, staff = renewal_base_url, availability_staff
    with recorded_note(capture_page, base, staff, "2036-08-03") as (page, version):
        if not supported(page):
            return
        page.locator('[data-capture-action="start"]').click()
        panel = page.locator("[data-scribe-capture]")
        expect(panel).to_have_attribute("data-phase", "recording")
        audio, discard = (
            page.locator("[data-capture-dialog]"),
            ending_button(page, "discard"),
        )
        # A double click answers nothing: "Parar e manter o áudio" lies over the ending.
        discard.click()
        there = element_box(audio.locator('[data-capture-choice="stop"]'))
        page.keyboard.press("Escape")
        with still_a_draft(staff, version):
            page.mouse.dblclick(*where_both_lie(page, discard, there))
            expect(audio).to_be_visible()
            expect(panel).to_have_attribute("data-phase", "recording")
        page.keyboard.press("Escape")
        ending_button(page, "finalize").click()
        held: list[Route] = []
        page.route("**/scribe/control/", lambda route: held.extend([route]))
        with page.expect_request("**/scribe/control/"):
            audio.locator('[data-capture-choice="stop"]').click()
        expect(audio).to_be_visible()
        page.keyboard.press("Escape")
        expect(audio).to_be_hidden()
        # Another ending, while the recording is still about to stop, asks for itself.
        discard.click()
        expect(audio).to_be_visible()
        for route in held:
            route.continue_()
        page.unroute("**/scribe/control/")
        expect(panel).to_have_attribute("data-phase", "done")
        expect(audio).to_be_visible()
        assert version_state(staff, version) == "draft"
        # With nothing left to stop or to save, one press behind the question discards.
        audio.locator('[data-capture-choice="keep"]').focus()
        with held_key(page, "Enter") as repeat:
            repeat()
        with still_a_draft(staff, version):
            expect(audio).to_be_hidden()
            expect(discard).to_be_focused()
        expect(page.locator("[data-version]")).to_have_attribute("data-state", "draft")
        click_to_navigate(ending_button(page, "finalize"))
        expect_ended(page, staff, version, action="finalize", note=(2, SOAP))


def test_a_recording_that_starts_behind_the_note_s_question_is_settled_too(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """The microphone was asked for first and opens only while the question stands."""
    base, staff = renewal_base_url, availability_staff
    with recorded_note(capture_page, base, staff, "2036-08-04") as (page, version):
        if not supported(page):
            return
        drop_saves(page, "locked-by-other")
        held: list[Route] = []
        page.route("**/scribe/control/", lambda route: held.extend([route]))
        with page.expect_request("**/scribe/control/"):
            page.locator('[data-capture-action="start"]').click()
        ending_button(page, "discard").click()
        discard = page.locator("#context-switch-dialog [data-context-discard]")
        expect(discard).to_be_enabled()
        for route in held:
            route.continue_()
        page.unroute("**/scribe/control/")
        panel = page.locator("[data-scribe-capture]")
        expect(panel).to_have_attribute("data-phase", "recording")
        discard.click()
        audio = page.locator("[data-capture-dialog]")
        expect(audio).to_be_visible()
        audio.locator('[data-capture-choice="keep"]').click()
        expect(audio).to_be_hidden()
        expect(panel).to_have_attribute("data-phase", "recording")
        assert version_state(staff, version) == "draft"


def test_consent_withdrawal_turns_the_microphone_off_and_retains_manual_care(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-27")
    page.locator('[data-capture-action="start"]').click()
    if not supported(page):
        save_manual_note(page)
        return
    panel = page.locator("[data-scribe-capture]")
    expect(panel).to_have_attribute(
        "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
    )
    identifier = page.locator("[data-capture-form] [name=session_id]").input_value()
    # The next upload's refusal and the authority poll race to observe the
    # withdrawal. Subscribe before revoking: whichever wins, the first
    # recovery state is the one consent-revocation state, and one stop follows.
    page.evaluate("""() => {
      const panel = document.querySelector('[data-scribe-capture]');
      window.__scribeRevocation = new Promise(resolve => {
        const interrupted = event => {
          if (event.detail.phase !== 'recovery') return;
          panel.removeEventListener('scribe:state', interrupted);
          resolve({
            state: panel.dataset.state,
            revoked: panel.querySelector('[data-capture-status]').textContent ===
              panel.getAttribute('data-text-revoked'),
          });
        };
        panel.addEventListener('scribe:state', interrupted);
      });
    }""")

    def stop_ack(response: Response) -> bool:
        payload = response.request.post_data_json
        return (
            response.url.endswith("/scribe/control/")
            and isinstance(payload, dict)
            and payload.get("action") == "stop"
        )

    with page.expect_response(stop_ack, timeout=20_000) as stopped:
        assert (
            fixture_command(
                availability_staff,
                {
                    "SCRIBE_FIXTURE_ACTION": "revoke",
                    "SCRIBE_FIXTURE_SESSION": identifier,
                },
            )
            == b"SCRIBE_FIXTURE_REVOKED"
        )
        first = evaluate_js(page, "() => window.__scribeRevocation", timeout=20_000)
    assert first == {"state": "permission-denied", "revoked": True}
    assert stopped.value.status == 200
    expect(panel).to_have_attribute("data-state", "permission-denied")
    assert page.evaluate("() => window.__scribeStops") >= 1
    assert inspect_capture(page, availability_staff)["state"] == "stopped_revoked"
    page.set_viewport_size({"width": 390, "height": 480})
    panel.locator('[data-capture-action="cancel"]').click()
    panel.locator('[data-capture-choice="cancel"]').click()
    expect(panel.locator("[data-capture-dialog]")).to_be_hidden()
    reason = panel.locator("[data-capture-status]")
    expect(reason).to_be_focused()
    expect(panel).to_have_attribute("data-state", "permission-denied")
    assert_seen(reason)
    save_manual_note(page)


def test_native_stop_and_manual_save_need_no_javascript(
    capture_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    fake_microphone(page)
    open_capture(page, renewal_base_url, availability_staff, "2036-04-28")
    page.locator('[data-capture-action="start"]').click()
    if not supported(page):
        save_manual_note(page)
        return
    expect(page.locator("[data-scribe-capture]")).to_have_attribute(
        "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
    )
    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        java_script_enabled=False, storage_state=page.context.storage_state()
    )
    try:
        native = context.new_page()
        goto_settled(native, page.url)
        click_to_navigate(native.locator('[data-capture-action="stop"]'))
        note = "SINTETICO-40: cuidado manual sem JavaScript."
        native.locator("#id_subjective").fill(note)
        click_to_navigate(native.locator('button[value="save"]'))
        expect(native.locator("#id_subjective")).to_have_value(note)
        expect(page.locator("[data-scribe-capture]")).to_have_attribute(
            "data-phase", "recovery", timeout=15000
        )
        assert page.evaluate("() => window.__scribeStops") >= 1
    finally:
        context.close()


def test_transcript_pending_incomplete_final_and_manual_care(
    capture_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    page = capture_page
    page.route(
        "**/static/vendor/axe/axe.min.js",
        lambda route: route.continue_(
            headers={
                key: value
                for key, value in route.request.headers.items()
                if key.lower() not in {"if-modified-since", "if-none-match"}
            }
        ),
    )
    open_capture(page, renewal_base_url, availability_staff, "2036-05-08")
    panel = page.locator("[data-scribe-capture]")
    form = panel.locator("[data-capture-form]")
    token = form.locator('[name="encounter_token"]').input_value()
    headers = {
        "X-CSRFToken": form.locator('[name="csrfmiddlewaretoken"]').input_value(),
        "Referer": page.url,
    }
    control = panel.get_attribute("data-control-url")
    upload = panel.get_attribute("data-chunk-url")
    assert control is not None
    assert upload is not None
    authorized = page.request.post(
        urljoin(renewal_base_url, control),
        data={
            "action": "authorize",
            "encounter_token": token,
            "command_id": str(uuid4()),
        },
        headers=headers,
    )
    assert authorized.status == 200
    session = authorized.json()["session_id"]
    started = page.request.post(
        urljoin(renewal_base_url, control),
        data={
            "action": "start",
            "encounter_token": token,
            "command_id": str(uuid4()),
            "session_id": session,
        },
        headers=headers,
    )
    assert started.status == 200
    epoch = started.json()["epoch"]
    audio = b"SINTETICO-41-ASR-AUDIO"
    received = page.request.post(
        urljoin(renewal_base_url, upload),
        data={
            "session_id": session,
            "epoch": epoch,
            "track": "microphone",
            "seq": 0,
            "sha256": sha256(audio).hexdigest(),
            "duration_ms": 2000,
            "codec": "audio/webm;codecs=opus",
            "bytes": b64encode(audio).decode("ascii"),
        },
        headers={**headers, "X-Encounter-Token": token},
    )
    assert received.status == 200
    assert received.json()["ack"] == "received"
    stopped = page.request.post(
        urljoin(renewal_base_url, control),
        data={
            "action": "stop",
            "encounter_token": token,
            "command_id": str(uuid4()),
            "session_id": session,
            "expected_epoch": epoch,
            "last_seq": 1,
        },
        headers=headers,
    )
    assert stopped.status == 200
    assert stopped.json()["state"] == "stopped"
    click_to_navigate(page.locator('form[action$="/scribe/transcript/"] button'))
    expect(page.locator("[data-transcript-state]")).to_have_attribute(
        "data-transcript-state", "transcription_pending"
    )
    expect(page.locator("[data-transcription-disabled]")).to_be_visible()
    expect(page.locator("#transcript-coverage-title")).to_be_visible()
    for width in (1280, 375):
        page.set_viewport_size({"width": width, "height": 1000})
        assert page.evaluate(
            "() => document.documentElement.scrollWidth <= window.innerWidth"
        )
        full_page_screenshot(
            page, renewal_artifact_root / f"transcript-pending-{width}.png"
        )
    check_page(page, renewal_base_url, renewal_artifact_root, "transcript-pending")
    click_to_navigate(page.locator('button[value="finalize"]'))
    expect(page.locator("[data-focus-error]")).to_be_visible()
    expect(page.locator("[data-transcript-state]")).to_have_attribute(
        "data-transcript-state", "transcription_pending"
    )
    page.locator('[name="acknowledge_incomplete"]').check()
    click_to_navigate(page.locator('button[value="finalize"]'))
    expect(page.locator("[data-transcript-state]")).to_have_attribute(
        "data-transcript-state", "final"
    )
    expect(page.locator("#transcript-coverage-title")).to_be_visible()
    click_to_navigate(page.locator('button[value="refresh"]'))
    expect(page.locator("[data-transcript-state]")).to_have_attribute(
        "data-transcript-state", "final"
    )
    check_page(page, renewal_base_url, renewal_artifact_root, "transcript-final")
    full_page_screenshot(page, renewal_artifact_root / "transcript-final.png")
    click_to_navigate(page.locator('a[href$="/encounter/"]'))
    expect(page.locator("#soap-form")).to_be_visible()
    save_manual_note(page)


def test_a_status_poll_never_interrupts_the_clients_own_stop(
    outage_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    # race-rootcause, Round 11: a 5 s status poll that returned after this
    # client's own stop committed read "stopped" as an external stop and
    # forced recovery. The poll is held as it leaves, Stop is applied and
    # delivered first, then the stale poll lands.
    #
    # No page clock: advancing it moves performance.now(), which the capture
    # reads to size audio slices (Round 16). The product's own 5 s poll fires
    # on its schedule, and the race runs inside the page (M6-1): no driver
    # round trip sits inside the product's 5 s fetch deadline.
    page = outage_page
    fake_microphone(page)
    # A day no other scribe test seeds: the availability exclusion constraint
    # refuses a second active window for the same practitioner.
    open_capture(page, renewal_base_url, availability_staff, "2036-05-12")
    page.locator('[data-capture-action="start"]').click()
    panel = page.locator("[data-scribe-capture]")
    if not supported(page):
        expect(panel).to_have_attribute("data-state", "disabled")
        save_manual_note(page)
        return
    expect(panel).to_have_attribute(
        "data-received", re.compile(r"^[1-9][0-9]*$"), timeout=15000
    )
    control = panel.get_attribute("data-control-url")
    assert control is not None
    # One page promise carries the whole race; any failed step rejects it with
    # its reason, which fails the test.
    page.evaluate(RACE_STOP_AGAINST_HELD_POLL_JS, control)
    outcome = page.evaluate("() => window.__scribeRace.outcome")
    assert outcome["phaseAtStatus"] == "recording"
    assert outcome["statusState"] == "stopped"
    assert "recovery" not in outcome["phases"]
    assert outcome["finalPhase"] == "done"
    expect(panel).to_have_attribute("data-phase", "done")
