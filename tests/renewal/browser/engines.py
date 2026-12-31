"""Browser engine selection and mobile emulation profiles for runner suites.

The renewal runner exports ``CLINIC_BROWSER_ENGINE`` (``chromium`` by default,
keeping CI parity) and the resolved executable for that engine. An unknown
engine fails the suite; it never skips and never falls back to Chromium.

Mobile profiles mirror Playwright 1.61's ``iPhone 15`` and ``Pixel 8``
device descriptors (viewport, device scale factor, user agent) with touch
enabled, so a suite can assert touch-first layouts on every engine.

Two browser capabilities are not uniform across engines in the pinned
Playwright 1.61.0, so this module owns the one place each differs:

* Camera/microphone. Chromium runs real fake capture devices
  (``--use-fake-device-for-media-stream``) behind its real permission model.
  Playwright cannot grant ``camera``/``microphone`` on Firefox or WebKit
  (``BrowserContext.grant_permissions`` raises "Unknown permission: camera";
  https://github.com/microsoft/playwright/issues/20563 and
  https://github.com/microsoft/playwright/issues/7635; WebKit support landed
  only with WebKit r2332 in https://github.com/microsoft/playwright/pull/41836,
  newer than the pinned webkit-2311). There, ``install_media`` replaces
  ``getUserMedia`` with a synthetic source: live canvas and oscillator
  tracks, delivered through a loopback peer connection and gated by a
  context-level permission that ``grant_media`` flips at runtime. A denied
  request rejects with ``NotAllowedError``, as a browser denial does.
  A page without a capture permission offers only mDNS host candidates
  (``<uuid>.local``). Firefox resolves them itself; WebKit resolves them
  through Avahi on the system D-Bus, which the kill-domain sandbox removes
  with ``/run`` (ops/testing/kill_domain_payload.py). On WebKit the loopback
  therefore relays each mDNS candidate as this host's IPv4 interface
  addresses (``_interface_addresses``), and ICE pairs the one that answers.
  ``END_TRACK_JS`` ends the audio track like an unplugged device: a genuine
  source end on Firefox and WebKit, and a dispatched ``ended`` on
  Chromium's fake device, which cannot be unplugged.
* Clipboard. Chromium needs ``clipboard-read``/``clipboard-write`` grants.
  Firefox has no clipboard permissions in Playwright; WebKit maps only
  ``clipboard-read``, and its ``readText()`` still needs a user gesture.
  Every engine writes the clipboard on a user click. ``pasted_clipboard``
  reads it back with a real paste keystroke, which works on all three.
* Tap counting. Chromium counts a second tap within 400 ms of the first as its
  second click (``event.detail`` 2). Firefox and WebKit count every tap as a
  first click, and so does Safari on iOS (``completeSyntheticClick`` in
  ``WebPageIOS.mm``). ``tap_by_page_clock`` gives Chromium's taps the time of
  the page's clock, so a test that holds this clock says on every engine how
  far apart two taps are.
* Cancelled fetches. A navigation cancels an in-flight fetch on every
  engine (https://github.com/microsoft/playwright/issues/42823). WebKit
  also reports the cancellation of a same-origin fetch as a page error
  ("Fetch API cannot load <url> due to access control checks."), even when
  the page handles the rejection. ``watch_page_errors`` drops exactly that
  WebKit report for same-origin URLs and records everything else.
* Cancelled live streams. Sign-in ends on a page that opens a live stream
  (static/js/realtime.js). Leaving it cancels the stream while it opens or once
  it is open, and only Firefox logs that, as a console error. It words a refused
  or broken stream alike; only the request failure tells them apart.
  ``watch_cancelled_streams`` collects the two messages for each stream the
  browser itself cancelled, and ``unexpected_errors`` leaves out exactly those.
* Console. Chromium and WebKit log a failed HTTP response as "Failed to
  load resource: the server responded with a status of N (...)"; Firefox
  logs nothing (``logs_failed_responses``). A request refused by
  ``BrowserContext.set_offline`` is logged as ``net::ERR_INTERNET_DISCONNECTED``
  by Chromium and as "WebKit encountered an internal error" by WebKit
  (``offline_console``). Aborted routes are only ``info`` on WebKit.
* Request interception. On WebKit, ``page.route`` does not see requests
  from a page controlled by a fetch-handling service worker, even ones the
  worker passes through (the app's worker handles static GETs only). Suites
  that intercept requests open their contexts with
  ``service_workers="block"`` (https://playwright.dev/python/docs/api/class-page#page-route).
* Session history. On Firefox, Playwright's ``page.reload()`` corrupts
  session history: a later ``go_back()`` reloads the current entry instead
  of returning. It also never reports ``load`` once the app's service worker
  is registered for the page (reproduction: fix2/firefox-service-worker-probe.txt).
  The document's own ``location.reload()`` and
  ``history.back()`` walk the same history as the browser buttons on every
  engine, so journeys that reload and then go back use those. Firefox does
  not restore form controls on Back under Playwright, which disables its
  bfcache
  (https://github.com/microsoft/playwright/blob/main/browser_patches/firefox/preferences/playwright.cfg),
  so ``restores_forms_on_back`` gates the one scenario that resubmits a
  restored form.
* Clipped video. Playwright's headless WebKit (webkit-2311, WPE) never
  displays a MediaStream ``<video>`` inside an ``overflow: hidden`` box, so
  its ``readyState`` stays HAVE_NOTHING. Chromium and Firefox display it, and
  so does WebKit without the clip (reproduction:
  .omo/evidence/clinic-ops-premium-intelligence/task-14/fix1/webkit-clipped-mediastream-probe.txt).
  ``displays_clipped_video`` gates only the painted-first-frame check; on
  WebKit the element must still be playing a live camera track.
* Cross-origin opener policy. Firefox applies the app's
  ``Cross-Origin-Opener-Policy: same-origin`` (Django's default) by replacing
  the page's browsing context, and Playwright's profile keeps the
  replacement in the same content process
  (``fission.webContentIsolationStrategy`` 0). Juggler in the pinned
  firefox-1532 then gives the new context's message channel the old
  channel's identifier while restarting its message ids, so a reply the old
  channel never acknowledged answers one of the new channel's first events,
  which is lost. A page's first navigation from ``about:blank`` always
  replaces its context. patient-video@firefox lost the new document's
  ``Runtime.executionContextCreated``, so the next ``page.evaluate`` (the
  worker settle) never answered; losing ``Page.navigationCommitted`` instead
  hangs ``goto`` (https://github.com/microsoft/playwright/issues/42731,
  closed as fixed for Playwright 1.64; reproduction:
  .omo/evidence/clinic-ops-premium-intelligence/task-37/c2/st_01a134a9/FIREFOX-COOP-CHANNEL.md).
  ``launch`` and the throwaway Firefox profiles below therefore turn COOP
  processing off (``FIREFOX_USER_PREFS``): no browsing context is replaced,
  so no context ever has a second channel. The app still sends the header,
  and Chromium and WebKit still apply it: ``enforces_coop`` says which
  engines do, the smoke suite checks that the sign-in page severs a
  cross-origin opener there, and tests/core/test_opener_policy.py checks the
  exact header without any browser.
* Device scale factor. Firefox drops a context's ``device_scale_factor``
  whenever a ``Cross-Origin-Opener-Policy`` response swaps the browsing
  context group (every sign-in and form POST here; reproduction:
  .omo/evidence/clinic-ops-premium-intelligence/task-14/fix1/firefox-coop-dpr-probe.txt).
  ``new_context`` therefore applies a requested scale on Firefox through its
  own ``layout.css.devPixelsPerPx`` pref in a throwaway profile, which holds
  for every navigation. Other engines use ``browser.new_context`` unchanged.
  The pref alone is not enough: Playwright 1.61.0 sends every Firefox
  viewport with ``deviceScaleFactor || 1`` (coreBundle
  ``FFBrowserContext.doUpdateDefaultViewport``), an override that hides the
  pref until a COOP swap drops it. With COOP processing off (above) nothing
  drops it, so these profiles also request the scale themselves; the pref
  still holds if a swap ever comes back.
* Screenshot size. Firefox and WebKit refuse a screenshot taller or wider
  than 32767 device pixels ("Cannot take screenshot larger than 32767").
  ``full_page_screenshot`` captures such a page as consecutive full-width
  sections (``<name>-partN.png``) that together cover the whole page, on
  every engine; ``full_page_clip`` captures one document rect and refuses a
  rect past the limit. Only these two call ``screenshot(full_page=True)``
  (tests/renewal/test_browser_runner.py guards it), so a page that grows past
  the limit at a narrow width cannot fail a suite's capture.
* Screenshot cost. WebKit's capture is CPU-bound: on 4 CPUs at a 100% CPU
  quota, scrolling a showcase block into view and taking its element
  screenshot costs 280 ms on WebKit against 101 ms on Chromium, whose capture
  is paced by frames and does not slow down (reproduction:
  fix3/webkit-capture-cost-probe.txt). On the hosted runner the component
  matrix's 273 element screenshots per case took WebKit 73-88 s (46-50 s
  locally), past the runner's 900 s pytest bound. Capture cost there is
  mostly per capture: a 1280x8100 document rect costs 574 ms against 206 ms
  for the 1280x900 viewport, so the matrix crops its blocks from a few tall
  captures instead.
* Off-screen capture. A full-page screenshot clip paints a document rect
  far below the viewport exactly as the viewport would on Chromium (crops
  match ``block.screenshot()`` pixel for pixel) and WebKit (the same
  anti-aliasing differences as a viewport crop). In the 320px matrix,
  Firefox paints some boxes of blocks 49700-72700px down the page 1px off
  and one block 1px taller, which a crop from the viewport does not show
  (reproduction: fix3/matrix-capture-equality-probe.txt).
  ``paints_offscreen_clips_like_the_viewport`` picks the capture: document
  strips, or on Firefox the viewport scrolled to the block.
* Element size. Playwright's Firefox backend builds ``bounding_box()`` from
  the float32 corner points of Gecko's privileged ``getBoxQuads()`` and
  subtracts the edges (Juggler ``PageAgent._getNodeBoundingBox``), so a box
  that straddles a power-of-two coordinate (512, 1024, 2048px) measures up
  to 2^-13 px off: a 44px button at y~1024 measured 43.9998779296875 on the
  hosted runner. ``getBoundingClientRect()`` is exact on Firefox, and so is
  ``bounding_box()`` on Chromium and WebKit, at device scale factor 1 and 2
  and with JavaScript disabled (reproduction:
  fix3/firefox-bounding-box-float32-probe.txt). ``element_box`` takes a
  Firefox box's width and height from ``getBoundingClientRect()``.
* Keyboard focus reveal. On Tab, only Chromium always scrolls the focused
  control's whole box into view. WebKit scrolls a text field only as far as
  its caret line, sometimes leaving only a few pixels of the field on
  screen. Firefox leaves 32-34 of the component showcase's stops
  partly past the viewport edge (inline-flex links, padded fields, dialog
  specimens, grid cells), and after Tab from a text area whose caret is at its
  start it does not scroll to the next control at all; Chromium leaves no stop
  outside the viewport on the same page (reproductions:
  fix2/firefox-focus-after-textarea-probe.txt,
  .omo/evidence/clinic-ops-premium-intelligence/task-14/fix2/webkit-text-control-focus-reveal-probe.txt
  and focus-reveal-probes.txt). ``focus_reveal`` says what each engine
  guarantees: the whole box, part of it (WCAG 2.4.11 minimum), or on Firefox
  nothing. There, the walk brings the control to view itself and then requires
  the whole box on screen; nothing may be clipped sideways anywhere.
* Extra tab stops. Firefox also stops on ``<dialog>`` elements and on scroll
  containers such as a horizontally scrolling tab list, and WebKit on scroll
  containers at narrow widths; Chromium stops only on the controls
  themselves. On the component showcase, Firefox visits 435 stops where 396
  controls are tabbable, and WebKit visits 422 at 375px (reproduction:
  fix2/firefox-extra-tab-stops-probe.txt). ``focuses_dialogs_and_scrollers``
  lets a tab-order walk accept exactly those extra stops.
* Tab past the end. Chromium and WebKit move focus out of the document
  after the last control; headless Firefox keeps it on the last control
  (reproduction: fix2/firefox-tab-past-end-probe.txt). A tab-order walk
  ends when focus leaves the document or stops moving; its stop count still
  proves that no control was skipped.
* Scroll width of flex/grid boxes. Firefox includes a flex/grid box's
  inline-end padding in ``scrollWidth`` once content passes the content box.
  Chromium measures to the padding edge. With the same font (DejaVu Sans),
  "Horário" overflows a 48px content box on both engines, but only Firefox
  reports 83 > 72 (reproduction: fix2/firefox-flex-scrollwidth-probe.txt).
  ``scroll_width_includes_flex_end_padding`` lets an overflow check measure
  to the padding edge on every engine.
* Service workers. In Playwright's Firefox, a page reached by navigation is
  never controlled when the worker returns without ``respondWith`` (the
  app's worker does this for navigations). Only the page that
  ``clients.claim()`` reaches is controlled
  (https://github.com/microsoft/playwright/issues/37012; real Firefox does
  not do this). In WebKit, ``set_offline`` breaks every request a
  controlling worker would answer
  (https://github.com/microsoft/playwright/issues/42775).
  ``navigations_are_worker_controlled`` and ``worker_answers_offline`` gate
  those checks; the worker cache contents are asserted on every engine.
  ``offline_navigation_error`` gives each engine's offline navigation error.
* 200% zoom. ``zoom_200`` opens the page in a context with a halved viewport
  (640x450) at device scale factor 2. This proxy works on every engine.
  Real browser zoom has no Playwright API
  (https://github.com/microsoft/playwright/issues/2497), so
  ``browser_zoom_200`` uses Chromium's own zoom setting
  (``chrome.settingsPrivate``), Firefox's ``layout.css.devPixelsPerPx`` pref
  and the proxy on WebKit. All three give the same 640x450 CSS viewport at
  devicePixelRatio 2.
  ``zoom_screenshot`` captures a real-zoom page through DevTools, because
  Playwright's full-page clip is in CSS pixels.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import shutil
import socket
import struct
import tempfile
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

import pytest

from renewal.browser._navigation import expect_document, goto_settled
from renewal.browser._page_wait import evaluate_js

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from playwright.sync_api import (
        Browser,
        BrowserContext,
        CDPSession,
        Error,
        FloatRect,
        Locator,
        Page,
        Playwright,
        Request,
    )

ENGINES: Final = ("chromium", "firefox", "webkit")
DEFAULT_ENGINE: Final = "chromium"
CHROMIUM_ARGS: Final = ("--no-sandbox", "--disable-dev-shm-usage")
CHROMIUM_FAKE_MEDIA_ARG: Final = "--use-fake-device-for-media-stream"
# Every Firefox the suites start (see Cross-origin opener policy above).
FIREFOX_USER_PREFS: Final[dict[str, str | float | bool]] = {
    "browser.tabs.remote.useCrossOriginOpenerPolicy": False,
    # Form history's dropdown is browser chrome: invisible to the page video and
    # to the hit test, it swallowed a submit click right below a field whose
    # value an earlier width case had submitted (race-rootcause, Rounds 10/12).
    "browser.formfill.enable": False,
}
MEDIA_PERMISSIONS: Final = ("camera", "microphone")
CLIPBOARD_PERMISSIONS: Final = ("clipboard-read", "clipboard-write")
PASTE_TARGET_JS: Final = """() => {
  const target = document.createElement('textarea');
  target.setAttribute('data-test-paste-target', '');
  document.body.append(target);
  target.focus();
}"""
PASTED_JS: Final = """() => {
  const target = document.querySelector('[data-test-paste-target]');
  const value = target.value;
  target.remove();
  return value;
}"""
ZOOM_200_SCALE: Final = 2
CHROME_SET_ZOOM_JS: Final = """(factor) => new Promise((resolve, reject) => {
  chrome.settingsPrivate.setDefaultZoom(factor, () => {
    if (chrome.runtime.lastError) {
      reject(new Error(chrome.runtime.lastError.message));
    } else { resolve(); }
  });
})"""
CHROME_GET_ZOOM_JS: Final = """() => new Promise(resolve =>
  chrome.settingsPrivate.getDefaultZoom(resolve))"""
SYNTHETIC_MEDIA_BINDING: Final = "__clinicSyntheticMediaGranted"
# Replaces getUserMedia with live synthetic tracks: a repainting canvas for
# video (it paints its first frame at once) and an oscillator for audio,
# delivered through a loopback RTCPeerConnection. They are real
# MediaStreamTracks, so enabled, readyState and stop() behave as they do for
# devices, and __clinicSyntheticMedia.end(track) ends audio or video the way
# an unplugged device does: the source stops and the track fires a
# genuine "ended". Firefox never delivers a script-dispatched "ended" to a
# MediaStreamTrack listener. Browsers exempt real capture streams from
# autoplay restrictions; WebKit does not know these streams are capture
# streams, so an autoplay element given one is started explicitly, as a
# capture stream would be. WebKit also never renders a stream assigned to a
# <video> un-hidden in the same task before any layout (the patient device
# test does this); the element is laid out first. Whether real Safari does
# the same with a real camera is left to docs/qa/real-device-protocol.md.
SYNTHETIC_MEDIA_JS: Final = """(() => {
  // Patch the prototype: WebKit can hand the page a navigator.mediaDevices
  // instance that never saw an own-property override made at document start.
  const proto = window.MediaDevices && MediaDevices.prototype;
  if (!proto) return;
  const endings = new WeakMap();
  const captured = new WeakSet();
  const resources = {peers: [], audio: [], closing: []};
  // Set by install_media on WebKit only (module docstring, Camera).
  const addresses = window.__clinicSyntheticMediaAddresses || [];
  const reachable = (candidate) => {
    if (!addresses.length || !(candidate.address || '').endsWith('.local')) {
      return [candidate];
    }
    return addresses.map((address) => new RTCIceCandidate({
      candidate: candidate.candidate.replace(candidate.address, address),
      sdpMid: candidate.sdpMid,
      sdpMLineIndex: candidate.sdpMLineIndex,
      usernameFragment: candidate.usernameFragment,
    }));
  };
  const srcObject = Object.getOwnPropertyDescriptor(
    HTMLMediaElement.prototype, 'srcObject');
  Object.defineProperty(HTMLMediaElement.prototype, 'srcObject', {
    ...srcObject,
    set(value) {
      const synthetic = Boolean(value) && captured.has(value);
      if (synthetic) this.getBoundingClientRect();
      srcObject.set.call(this, value);
      if (synthetic && this.autoplay) {
        this.play().catch(() => {});
      }
    },
  });
  window.__clinicSyntheticMedia = {
    resources,
    end: (track) => {
      const end = endings.get(track);
      if (!end) throw new Error('not a synthetic media track');
      end();
    },
  };
  const loopback = async (source) => {
    const sender = new RTCPeerConnection();
    const receiver = new RTCPeerConnection();
    resources.peers.push(sender, receiver);
    const relay = (peer) => (event) => {
      if (event.candidate) {
        reachable(event.candidate).forEach((candidate) =>
          peer.addIceCandidate(candidate));
      }
    };
    sender.onicecandidate = relay(receiver);
    receiver.onicecandidate = relay(sender);
    const received = new Promise((resolve, reject) => {
      let incoming = null;
      const ready = () => {
        const states = [sender.connectionState, receiver.connectionState];
        const failed = states.some(state =>
          state === 'failed' || state === 'closed') ||
          Boolean(incoming && incoming.track.readyState === 'ended');
        if (!failed && (!incoming || incoming.track.muted ||
            states.some(state => state !== 'connected'))) return;
        sender.removeEventListener('connectionstatechange', ready);
        receiver.removeEventListener('connectionstatechange', ready);
        if (incoming) {
          incoming.track.removeEventListener('unmute', ready);
          incoming.track.removeEventListener('ended', ready);
        }
        if (failed) {
          reject(new DOMException(
            'Synthetic media unavailable before readiness', 'NotReadableError'));
        } else {
          resolve(incoming);
        }
      };
      sender.addEventListener('connectionstatechange', ready);
      receiver.addEventListener('connectionstatechange', ready);
      receiver.ontrack = (event) => {
        incoming = event;
        incoming.track.addEventListener('unmute', ready);
        incoming.track.addEventListener('ended', ready);
        ready();
      };
    });
    sender.addTrack(source);
    await sender.setLocalDescription(await sender.createOffer());
    await receiver.setRemoteDescription(sender.localDescription);
    await receiver.setLocalDescription(await receiver.createAnswer());
    await sender.setRemoteDescription(receiver.localDescription);
    const {track, transceiver} = await received;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      sender.onicecandidate = null;
      receiver.onicecandidate = null;
      source.stop();
      sender.close();
      receiver.close();
    };
    const stop = track.stop.bind(track);
    track.stop = () => {
      stop();
      release();
    };
    endings.set(track, () => {
      transceiver.stop();
      release();
    });
    return track;
  };
  const videoSource = () => {
    const canvas = document.createElement('canvas');
    canvas.width = 320;
    canvas.height = 240;
    const paint = canvas.getContext('2d');
    const track = canvas.captureStream(15).getVideoTracks()[0];
    let frame = 0;
    const draw = () => {
      if (track.readyState === 'ended') return;
      paint.fillStyle = frame % 2 ? '#0f2d3a' : '#12303d';
      paint.fillRect(0, 0, canvas.width, canvas.height);
      frame += 1;
      requestAnimationFrame(draw);
    };
    draw();
    return track;
  };
  const audioSource = () => {
    // WebKit/WPE 2311 twice hit SIGSEGV in WebKitWebRTCSig at
    // libgstaudio-1.0.so.0.2402.0+0x638d8 while this loopback initialized.
    // WebKit bug 323217 (320924@main) fixes underfed, non-48 kHz capture:
    // Source/WebCore/platform/mediastream/libwebrtc/gstreamer/
    // RealtimeOutgoingAudioSourceLibWebRTC.cpp, pullAudioData().
    // Use 48 kHz to bypass that resampler while retaining native RTC
    // and genuine source-ended events.
    const audio = new AudioContext({sampleRate: 48000});
    resources.audio.push(audio);
    const tone = audio.createOscillator();
    const sink = audio.createMediaStreamDestination();
    tone.connect(sink);
    tone.start();
    const track = sink.stream.getAudioTracks()[0];
    const stop = track.stop.bind(track);
    let released = false;
    track.stop = () => {
      if (released) return;
      released = true;
      stop();
      tone.stop();
      tone.disconnect();
      resources.closing.push(audio.close().catch(() => {}));
    };
    return track;
  };
  proto.getUserMedia = async function getUserMedia(constraints = {}) {
    if (!(await window.__clinicSyntheticMediaGranted())) {
      throw new DOMException('Permission denied', 'NotAllowedError');
    }
    const sources = [];
    if (constraints.video) sources.push(videoSource());
    if (constraints.audio) sources.push(audioSource());
    if (!sources.length) throw new TypeError('audio or video must be requested');
    const tracks = sources.map(loopback);
    const stream = new MediaStream(await Promise.all(tracks));
    captured.add(stream);
    return stream;
  };
})();"""
_SYNTHETIC_GRANTS: weakref.WeakKeyDictionary[BrowserContext, dict[str, bool]] = (
    weakref.WeakKeyDictionary()
)


@dataclass(frozen=True, slots=True)
class MobileProfile:
    """One emulated phone: CSS viewport, pixel density and user agent."""

    label: str
    width: int
    height: int
    device_scale_factor: float
    user_agent: str


MOBILE_PROFILES: Final = {
    "iphone-15": MobileProfile(
        label="iPhone 15",
        width=393,
        height=659,
        device_scale_factor=3,
        user_agent=(
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X)"
            " AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.5"
            " Mobile/15E148 Safari/604.1"
        ),
    ),
    "pixel-8": MobileProfile(
        label="Pixel 8",
        width=412,
        height=839,
        device_scale_factor=2.625,
        user_agent=(
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/149.0.7827.55 Mobile Safari/537.36"
        ),
    ),
}


def selected_engine() -> str:
    """Return the runner-selected engine; an unknown name fails the suite."""
    engine = os.environ.get("CLINIC_BROWSER_ENGINE", "") or DEFAULT_ENGINE
    if engine not in ENGINES:
        pytest.fail(f"CLINIC_BROWSER_ENGINE names an unsupported engine: {engine}")
    return engine


END_TRACK_JS: Final = """() => {
  const stream = document.querySelector('[data-self-video]').srcObject;
  const track = stream.getAudioTracks()[0];
  if (window.__clinicSyntheticMedia) {
    window.__clinicSyntheticMedia.end(track);
  } else {
    track.dispatchEvent(new Event('ended'));
  }
}"""


def launch(
    driver: Playwright, engine: str, executable: str, *, media: bool = False
) -> Browser:
    """Launch ``engine`` from the runner-resolved executable, never another."""
    if engine == "chromium":
        args = [*CHROMIUM_ARGS, *([CHROMIUM_FAKE_MEDIA_ARG] if media else [])]
        return driver.chromium.launch(executable_path=executable, args=args)
    browser_type = {"firefox": driver.firefox, "webkit": driver.webkit}[engine]
    if engine == "firefox":
        return browser_type.launch(
            executable_path=executable,
            firefox_user_prefs={
                **FIREFOX_USER_PREFS,
                **(
                    {
                        "media.navigator.streams.fake": True,
                        "media.navigator.permission.disabled": True,
                    }
                    if media
                    else {}
                ),
            },
        )
    return browser_type.launch(executable_path=executable)


def launch_selected(driver: Playwright, *, media: bool = False) -> Browser:
    """Launch the runner-selected engine for a suite that owns its browser."""
    return launch(
        driver,
        selected_engine(),
        os.environ["CLINIC_RENEWAL_BROWSER_EXECUTABLE"],
        media=media,
    )


def launch_with_scrollbars(browser: Browser) -> Browser:
    """Start a second Chromium whose scrollbars take room, as they do on Windows.

    Playwright starts headless Chromium with ``--hide-scrollbars``. The switch is
    Chromium's own, so only a Chromium run may call this.
    """
    assert browser.browser_type.name == "chromium"
    return browser.browser_type.launch(
        executable_path=os.environ["CLINIC_RENEWAL_BROWSER_EXECUTABLE"],
        args=list(CHROMIUM_ARGS),
        ignore_default_args=["--hide-scrollbars"],
    )


def _engine_of(context: BrowserContext) -> str:
    browser = context.browser
    assert browser is not None
    return browser.browser_type.name


def compose_without_committing(field: Locator, text: str) -> None:
    """Leave an IME composition open in the focused field."""
    page = field.page
    if _engine_of(page.context) == "chromium":
        session = page.context.new_cdp_session(page)
        try:
            session.send(
                "Input.imeSetComposition",
                {"text": text, "selectionStart": len(text), "selectionEnd": len(text)},
            )
        finally:
            session.detach()
        return
    # Firefox and WebKit expose no CDP IME. Deliver the DOM event sequence,
    # not a fill (which would send a non-composing input first).
    evaluate_js(
        field,
        """(field, text) => {
          const start = new CompositionEvent("compositionstart", {bubbles: true});
          field.dispatchEvent(start);
          field.value = text;
          field.dispatchEvent(new InputEvent("input", {
            data: text, inputType: "insertCompositionText",
            bubbles: true, isComposing: true
          }));
        }""",
        text,
    )


def grant_capture_audio(context: BrowserContext, origin: str) -> None:
    """Grant Chromium's native fake mic; Firefox grants its fake at launch."""
    if _engine_of(context) == "chromium":
        context.grant_permissions(["microphone"], origin=origin)


def install_media(
    context: BrowserContext, origin: str, *, granted: bool, scripted: bool = False
) -> None:
    """Set a fresh context's camera/microphone permission (before any page)."""
    if _engine_of(context) == "chromium" and not scripted:
        if granted:
            context.grant_permissions(list(MEDIA_PERMISSIONS), origin=origin)
        return
    state = {"granted": granted}
    _SYNTHETIC_GRANTS[context] = state
    context.expose_function(SYNTHETIC_MEDIA_BINDING, lambda: state["granted"])
    if _engine_of(context) == "webkit":
        addresses = json.dumps(_interface_addresses())
        context.add_init_script(
            f"window.__clinicSyntheticMediaAddresses = {addresses};"
        )
    context.add_init_script(SYNTHETIC_MEDIA_JS)


SIOCGIFADDR: Final = 0x8915


def _interface_address(probe: socket.socket, name: str) -> str | None:
    """Return one interface's IPv4 address, or None when it has none."""
    request = struct.pack("256s", name.encode()[:15])
    try:
        reply = fcntl.ioctl(probe.fileno(), SIOCGIFADDR, request)
    except OSError:
        return None
    return socket.inet_ntoa(reply[20:24])


def _interface_addresses() -> list[str]:
    """This host's IPv4 interface addresses, as WebKit's loopback relays them."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        found = [_interface_address(probe, name) for _, name in socket.if_nameindex()]
    return [address for address in found if address and not address.startswith("127.")]


def grant_media(context: BrowserContext, origin: str) -> None:
    """Grant camera/microphone later, as a user fixing the permission would."""
    if _engine_of(context) == "chromium" and context not in _SYNTHETIC_GRANTS:
        context.grant_permissions(list(MEDIA_PERMISSIONS), origin=origin)
        return
    _SYNTHETIC_GRANTS[context]["granted"] = True


def media_source(context: BrowserContext) -> str:
    """Describe the capture source a context's media comes from (evidence)."""
    if context not in _SYNTHETIC_GRANTS:
        return f"chromium {CHROMIUM_FAKE_MEDIA_ARG}"
    return f"{_engine_of(context)} synthetic canvas/oscillator getUserMedia"


OFFLINE_NAVIGATION_ERROR: Final = {
    "chromium": "ERR_INTERNET_DISCONNECTED",
    "firefox": "NS_ERROR_OFFLINE",
    "webkit": "WebKit encountered an internal error",
}
OFFLINE_CONSOLE: Final = {
    "chromium": "net::ERR_INTERNET_DISCONNECTED",
    "webkit": "WebKit encountered an internal error",
}


def logs_failed_responses(context: BrowserContext) -> bool:
    """Whether the engine logs a failed HTTP response to the console."""
    return _engine_of(context) != "firefox"


def assert_only_refused_document_logged(
    page: Page, errors: list[str], status: str, *, documents: int = 1
) -> None:
    """The console holds only the refused documents' own failed-response lines.

    Engines that log failed responses must log exactly one line per refused
    document; Firefox logs none, so there the console must be empty.
    """
    if logs_failed_responses(page.context):
        assert len(errors) == documents, errors
        assert all(re.search(rf"\b{status}\b", error) for error in errors), errors
    else:
        assert errors == [], errors


def failed_responses_logged() -> bool:
    """``logs_failed_responses`` for the runner-selected engine."""
    return selected_engine() != "firefox"


def new_context(
    browser: Browser,
    *,
    media: bool = False,
    **options: Any,  # noqa: ANN401 - Playwright options pass through
) -> BrowserContext:
    """``browser.new_context``; a device scale factor also survives on Firefox."""
    scale = options.pop("device_scale_factor", None)
    if scale is None or browser.browser_type.name != "firefox":
        if scale is not None:
            options["device_scale_factor"] = scale
        return browser.new_context(**options)
    state = options.pop("storage_state", None)
    profile = tempfile.mkdtemp(
        prefix="scale-profile-", dir=os.environ["CLINIC_RENEWAL_ARTIFACT_ROOT"]
    )
    context = browser.browser_type.launch_persistent_context(
        profile,
        executable_path=os.environ["CLINIC_RENEWAL_BROWSER_EXECUTABLE"],
        headless=True,
        device_scale_factor=scale,
        firefox_user_prefs={
            **FIREFOX_USER_PREFS,
            "layout.css.devPixelsPerPx": str(float(scale)),
            **(
                {
                    "media.navigator.streams.fake": True,
                    "media.navigator.permission.disabled": True,
                }
                if media
                else {}
            ),
        },
        **options,
    )
    context.on("close", lambda _: shutil.rmtree(profile, ignore_errors=True))
    if state is not None:
        context.set_storage_state(state)
    return context


def displays_clipped_video(context: BrowserContext) -> bool:
    """Whether a clipped MediaStream <video> reaches HAVE_CURRENT_DATA."""
    return _engine_of(context) != "webkit"


def focus_reveal(context: BrowserContext, *, text_entry: bool) -> str:
    """How much of a Tab-focused control the engine scrolls into view.

    ``"whole"`` (Chromium; WebKit except text fields), ``"visible"`` (at
    least part of the control, WCAG 2.4.11 Focus Not Obscured (Minimum): WebKit
    text fields, whose caret-line reveal can leave only a few pixels of the
    field on screen) or ``"none"`` (Firefox: after Tab from a text area it can
    leave the next control entirely off screen).
    """
    engine = _engine_of(context)
    if engine == "firefox":
        return "none"
    return "visible" if engine == "webkit" and text_entry else "whole"


def focuses_dialogs_and_scrollers(context: BrowserContext) -> bool:
    """Whether Tab also stops on <dialog> elements and scroll containers."""
    return _engine_of(context) != "chromium"


def paints_offscreen_clips_like_the_viewport(context: BrowserContext) -> bool:
    """Whether a full-page clip far below the viewport paints as on screen."""
    return _engine_of(context) != "firefox"


def scroll_width_includes_flex_end_padding(context: BrowserContext) -> bool:
    """Whether scrollWidth adds a flex/grid box's end padding past overflow."""
    return _engine_of(context) == "firefox"


def restores_forms_on_back(context: BrowserContext) -> bool:
    """Whether Back puts a form's typed/selected values back on this engine."""
    return _engine_of(context) != "firefox"


def history_reload(page: Page) -> None:
    """Reload the way the document's own Reload does (see Session history)."""
    with expect_document(page):
        page.evaluate("location.reload()")


def history_back(page: Page, url: str) -> None:
    """Go Back the way the document's own Back does, landing on ``url``."""
    with expect_document(page, url=url):
        page.evaluate("history.back()")


def offline_navigation_error(context: BrowserContext) -> str:
    """The error text of a navigation refused by ``set_offline``."""
    return OFFLINE_NAVIGATION_ERROR[_engine_of(context)]


def navigations_are_worker_controlled(context: BrowserContext) -> bool:
    """Whether a navigated page is controlled by the active service worker."""
    return _engine_of(context) != "firefox"


def enforces_coop(context: BrowserContext) -> bool:
    """Whether a COOP response severs a cross-origin opener on this engine.

    False only on Firefox, whose COOP processing the harness turns off (see
    Cross-origin opener policy); Chromium and WebKit apply the policy.
    """
    return _engine_of(context) != "firefox"


def worker_answers_offline(context: BrowserContext) -> bool:
    """Whether a controlling service worker can answer while ``set_offline``."""
    return _engine_of(context) == "chromium"


def offline_console(context: BrowserContext) -> str | None:
    """The console text for a request refused offline, if the engine logs one."""
    return OFFLINE_CONSOLE.get(_engine_of(context))


WEBKIT_CANCELLED_FETCH: Final = re.compile(
    r"Fetch API cannot load (?P<url>\S+) due to access control checks\."
)


def watch_page_errors(page: Page, sink: list[str]) -> None:
    """Append ``page``'s uncaught errors to ``sink`` (see module docstring)."""
    webkit = _engine_of(page.context) == "webkit"

    def record(error: Error) -> None:
        first_line = (error.stack or "").split("\n", 1)[0]
        cancelled = WEBKIT_CANCELLED_FETCH.fullmatch(first_line) if webkit else None
        if cancelled is not None and (
            urlsplit(cancelled["url"]).netloc == urlsplit(page.url).netloc
        ):
            return
        sink.append(str(error))

    page.on("pageerror", record)


CANCELLED_STREAM: Final = (
    "Firefox can\N{RIGHT SINGLE QUOTATION MARK}t establish a connection to the "
    "server at {}.",
    "The connection to {} was interrupted while the page was loading.",
)


def watch_cancelled_streams(page: Page, base: str) -> list[str]:
    """Collect what Firefox may log for the live streams ``page`` cancels itself.

    The list grows while the page lives; see Cancelled live streams above.
    """
    cancelled: list[str] = []

    def record(request: Request) -> None:
        if (
            request.url.startswith(base + "/rt/stream?t=")
            and request.failure == "NS_BINDING_ABORTED"
        ):
            cancelled.extend(
                f'[JavaScript Error: "{text.format(request.url)}" '
                f'{{file: "{base}/static/js/realtime.js" '
                for text in CANCELLED_STREAM
            )

    page.on("requestfailed", record)
    return cancelled


def unexpected_errors(errors: list[str], cancelled: list[str]) -> list[str]:
    """Return ``errors`` without the ``cancelled`` streams, every ticket masked.

    Call it after the journey's last step: both lists grow until then.
    """
    return [
        re.sub(r"\?t=[\w-]+", "?t=...", error)
        for error in errors
        if not error.startswith(tuple(cancelled))
    ]


MAX_CAPTURE_DEVICE_PX: Final = 32767
PAGE_EXTENT_JS: Final = """() => [
  document.documentElement.scrollWidth,
  document.documentElement.scrollHeight,
  devicePixelRatio,
]"""


def full_page_screenshot(page: Page, destination: Path) -> list[Path]:
    """Capture the whole page, in sections when it exceeds the pixel limit."""
    width, height, ratio = evaluate_js(page, PAGE_EXTENT_JS)
    section = int(MAX_CAPTURE_DEVICE_PX // ratio)
    if height <= section:
        page.screenshot(path=str(destination), full_page=True)
        written = [destination]
    else:
        written = []
        for index, top in enumerate(range(0, height, section), start=1):
            part = destination.with_name(
                f"{destination.stem}-part{index}{destination.suffix}"
            )
            clip: FloatRect = {
                "x": 0,
                "y": top,
                "width": width,
                "height": min(section, height - top),
            }
            page.screenshot(path=str(part), full_page=True, clip=clip)
            written.append(part)
    for path in written:
        path.chmod(0o600)
    return written


def full_page_clip(page: Page, clip: FloatRect) -> bytes:
    """Capture one document rect; a rect past the pixel limit fails loudly."""
    ratio = evaluate_js(page, "devicePixelRatio")
    extent = max(clip["width"], clip["height"]) * ratio
    assert extent <= MAX_CAPTURE_DEVICE_PX, (clip, ratio)
    return page.screenshot(full_page=True, clip=clip)


ELEMENT_SIZE_JS: Final = """(element) => {
  const rect = element.getBoundingClientRect();
  return [rect.width, rect.height];
}"""


def element_box(locator: Locator) -> FloatRect:
    """``locator.bounding_box()`` with the laid-out size on every engine.

    On Firefox the width and height come from ``getBoundingClientRect()``
    (see Element size); elsewhere the box is returned unchanged.
    """
    box = locator.bounding_box()
    assert box is not None, locator
    if _engine_of(locator.page.context) == "firefox":
        width, height = locator.evaluate(ELEMENT_SIZE_JS)
        box = {"x": box["x"], "y": box["y"], "width": width, "height": height}
    return box


def grant_clipboard(context: BrowserContext) -> None:
    """Let a user click copy to the clipboard on the context's engine."""
    if _engine_of(context) == "chromium":
        context.grant_permissions(list(CLIPBOARD_PERMISSIONS))


def pasted_clipboard(page: Page) -> str:
    """Return the clipboard text as a real paste keystroke delivers it."""
    page.evaluate(PASTE_TARGET_JS)
    page.keyboard.press("ControlOrMeta+V")
    value: str = page.evaluate(PASTED_JS)
    return value


def zoom_200(
    page: Page, *, java_script_enabled: bool = True
) -> tuple[BrowserContext, Page]:
    """Open a 200% zoom proxy page sharing ``page``'s signed-in session.

    The proxy page has loaded ``page.url`` once; the caller navigates it
    again after attaching its own listeners. Firefox drops the device scale
    factor when a ``Cross-Origin-Opener-Policy: same-origin`` response (the
    app's default) swaps the browsing context group on that first load.
    Re-applying the viewport restores it for every later navigation.
    """
    browser = page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": 640, "height": 450},
        device_scale_factor=ZOOM_200_SCALE,
        java_script_enabled=java_script_enabled,
        storage_state=page.context.storage_state(),
    )
    zoomed = context.new_page()
    goto_settled(zoomed, page.url)
    zoomed.set_viewport_size({"width": 640, "height": 450})
    return context, zoomed


CPU_CALIBRATION_JS: Final = """() => {
  const started = performance.now();
  let value = 0;
  for (let index = 0; index < 4000000; index += 1) value = (value + index) % 7919;
  return [performance.now() - started, value];
}"""


@contextmanager
def held_contact(
    page: Page, x: float, y: float, *, mouse: bool = False
) -> Iterator[None]:
    """Split a real touch on Chromium. Other drivers expose only atomic taps."""
    if mouse or _engine_of(page.context) != "chromium":
        page.mouse.move(x, y)
        page.mouse.down()
        try:
            yield
        finally:
            page.mouse.up()
        return
    session = page.context.new_cdp_session(page)
    try:
        session.send(
            "Input.dispatchTouchEvent",
            {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]},
        )
        try:
            yield
        finally:
            session.send(
                "Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []}
            )
    finally:
        session.detach()


def virtual_authenticator(page: Page) -> tuple[CDPSession, str]:
    """Create an empty synthetic platform authenticator on Chromium."""
    if _engine_of(page.context) != "chromium":
        pytest.fail("Virtual authenticators need Chromium DevTools")
    cdp = page.context.new_cdp_session(page)
    cdp.send("WebAuthn.enable", {"enableUI": False})
    result = cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            "options": {
                "protocol": "ctap2",
                "transport": "internal",
                "hasResidentKey": True,
                "hasUserVerification": True,
                "isUserVerified": True,
                "automaticPresenceSimulation": True,
            }
        },
    )
    authenticator_id = result["authenticatorId"]
    assert isinstance(authenticator_id, str)
    assert authenticator_id
    assert (
        cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})[
            "credentials"
        ]
        == []
    )
    return cdp, authenticator_id


def grant_notifications(context: BrowserContext, origin: str) -> bool:
    """Grant the notification permission where Playwright can; else say so."""
    if _engine_of(context) != "chromium":
        return False
    context.grant_permissions(["notifications"], origin=origin)
    return True


def deliver_push(page: Page, *, origin: str, data: str) -> bool:
    """Deliver a push message to the page's service worker; Chromium only.

    This exercises the worker's ``push`` handler through DevTools, not a real
    push service (FCM, APNs or Mozilla autopush), so it is L1 evidence only.
    """
    if _engine_of(page.context) != "chromium":
        return False
    session = page.context.new_cdp_session(page)
    registrations: list[str] = []

    def collect(event: dict[str, list[dict[str, str]]]) -> None:
        registrations.extend(item["registrationId"] for item in event["registrations"])

    session.on("ServiceWorker.workerRegistrationUpdated", collect)
    try:
        session.send("ServiceWorker.enable")
        # Events raised by enable are delivered while the next command runs.
        session.send("Runtime.evaluate", {"expression": "0"})
        assert registrations, "no service worker registration reported"
        session.send(
            "ServiceWorker.deliverPushMessage",
            {"origin": origin, "registrationId": registrations[0], "data": data},
        )
    finally:
        session.detach()
    return True


def tap_by_page_clock(page: Page, x: float, y: float) -> None:
    """Tap with a finger, on Chromium at the time that ``page.clock`` shows."""
    if _engine_of(page.context) != "chromium":
        page.touchscreen.tap(x, y)
        return
    session = page.context.new_cdp_session(page)
    at = evaluate_js(page, "() => Date.now()") / 1000
    for kind, fingers in (("touchStart", [{"x": x, "y": y}]), ("touchEnd", [])):
        session.send(
            "Input.dispatchTouchEvent",
            {"type": kind, "touchPoints": fingers, "timestamp": at},
        )
    session.detach()


def throttle_cpu(page: Page, rate: float) -> dict[str, object]:
    """Slow ``page``'s renderer ``rate`` times; Chromium DevTools only.

    Lighthouse's mobile profile runs at 4x CPU. Only Chromium exposes CPU
    throttling (``Emulation.setCPUThrottlingRate``); any other engine fails
    the caller instead of measuring unthrottled. The same fixed loop is timed
    before and after, so the evidence shows the slowdown actually applied.
    """
    if _engine_of(page.context) != "chromium":
        pytest.fail("CPU throttling needs Chromium DevTools")
    before = evaluate_js(page, CPU_CALIBRATION_JS)[0]
    session = page.context.new_cdp_session(page)
    session.send("Emulation.setCPUThrottlingRate", {"rate": rate})
    after = evaluate_js(page, CPU_CALIBRATION_JS)[0]
    return {
        "method": f"chromium Emulation.setCPUThrottlingRate rate={rate}",
        "calibration_ms": [before, after],
        "observed_ratio": after / before if before else None,
    }


def mobile_context(
    browser: Browser, profile: str, *, locale: str = "pt-BR"
) -> BrowserContext:
    """Open a touch-enabled context emulating one of ``MOBILE_PROFILES``."""
    device = MOBILE_PROFILES[profile]
    return browser.new_context(
        viewport={"width": device.width, "height": device.height},
        device_scale_factor=device.device_scale_factor,
        user_agent=device.user_agent,
        is_mobile=True,
        has_touch=True,
        locale=locale,
    )


@contextmanager
def browser_zoom_200(page: Page, profile_root: Path) -> Iterator[tuple[Page, str]]:
    """Yield a blank page, signed in like ``page``, at 200% zoom, plus the method.

    Navigate the yielded page after attaching listeners. Chromium applies its
    real default-zoom setting in a throwaway profile under ``profile_root``.
    Playwright has no browser zoom API
    (https://github.com/microsoft/playwright/issues/2497), so Firefox scales
    through its own ``layout.css.devPixelsPerPx`` pref in a throwaway profile.
    That pref survives every navigation, whereas the ``zoom_200`` proxy's
    scale factor is lost on each COOP browsing-context swap, such as a form
    POST. WebKit uses the ``zoom_200`` proxy.
    """
    browser = page.context.browser
    assert browser is not None
    engine = _engine_of(page.context)
    if engine == "firefox":
        with TemporaryDirectory(prefix="zoom-profile-", dir=profile_root) as profile:
            context = browser.browser_type.launch_persistent_context(
                profile,
                executable_path=os.environ["CLINIC_RENEWAL_BROWSER_EXECUTABLE"],
                headless=True,
                locale="pt-BR",
                viewport={"width": 640, "height": 450},
                device_scale_factor=2,
                firefox_user_prefs={
                    **FIREFOX_USER_PREFS,
                    "layout.css.devPixelsPerPx": "2.0",
                },
            )
            try:
                context.set_storage_state(page.context.storage_state())
                yield context.pages[0], "firefox layout.css.devPixelsPerPx=2 at 640x450"
            finally:
                context.close()
        return
    if engine == "webkit":
        context, zoomed = zoom_200(page)
        try:
            yield zoomed, "device_scale_factor=2 at 640x450 (Playwright #2497)"
        finally:
            context.close()
        return
    with TemporaryDirectory(prefix="zoom-profile-", dir=profile_root) as profile:
        context = browser.browser_type.launch_persistent_context(
            profile,
            executable_path=os.environ["CLINIC_RENEWAL_BROWSER_EXECUTABLE"],
            headless=True,
            locale="pt-BR",
            viewport={"width": 1280, "height": 900},
            args=list(CHROMIUM_ARGS),
        )
        try:
            context.set_storage_state(page.context.storage_state())
            settings = context.new_page()
            # Browser-internal page: no app worker to settle (guard allowlist).
            settings.goto("chrome://settings/appearance")
            settings.evaluate(CHROME_SET_ZOOM_JS, ZOOM_200_SCALE)
            assert settings.evaluate(CHROME_GET_ZOOM_JS) == ZOOM_200_SCALE
            settings.close()
            yield context.pages[0], "chrome.settingsPrivate.setDefaultZoom"
        finally:
            context.close()


def zoom_screenshot(page: Page, destination: Path) -> None:
    """Write a full-page capture of a ``browser_zoom_200`` page."""
    if _engine_of(page.context) != "chromium":
        full_page_screenshot(page, destination)
        return
    # Playwright's full_page clips to CSS pixels even at native browser zoom;
    # DevTools' screenshot clip uses device-independent pixels.
    session = page.context.new_cdp_session(page)
    try:
        layout = session.send("Page.getLayoutMetrics")
        assert layout["cssVisualViewport"]["zoom"] == ZOOM_200_SCALE
        screenshot = session.send(
            "Page.captureScreenshot",
            {
                "captureBeyondViewport": True,
                "clip": {**layout["contentSize"], "scale": 1},
            },
        )
        destination.write_bytes(base64.b64decode(screenshot["data"]))
    finally:
        session.detach()
