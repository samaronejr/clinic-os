"use strict";

function authFormFor(element) {
  return element instanceof Element ? element.closest("[data-auth-form]") : null;
}

function setAuthBusy(form, isBusy) {
  if (isBusy) {
    form.setAttribute("aria-busy", "true");
  } else {
    form.removeAttribute("aria-busy");
  }
  form.querySelectorAll('button[type="submit"]').forEach((button) => {
    if (button instanceof HTMLButtonElement) {
      button.disabled = isBusy;
    }
  });
}

function focusAuthError(root) {
  const errorSummary = root.querySelector("[data-focus-error]");
  if (errorSummary instanceof HTMLElement) {
    errorSummary.focus();
  }
}

function authNetworkNotice(form) {
  const notice = form.querySelector("[data-network-error]");
  return notice instanceof HTMLElement ? notice : null;
}

function showAuthNetworkNotice(form) {
  const notice = authNetworkNotice(form);
  if (notice) {
    notice.hidden = false;
    notice.focus();
  }
}

function hideAuthNetworkNotice(form) {
  const notice = authNetworkNotice(form);
  if (notice) {
    notice.hidden = true;
  }
}

// A warning above a board can move a button just as surely as a replacement.
function setLiveNotice(notice, visible) {
  if (!notice) return;
  const update = () => { notice.hidden = !visible; };
  if (!deferLiveRefresh(update, notice)) update();
}

// Keep a finger on A from activating B at the same coordinates. Defer only
// automatic reads and their notices, never a command or an access decision.
var deferLiveRefresh = (() => {
  let pressed = null;
  let leaving = null;
  let origin;
  const due = new Map();
  let releaseTimer, navigationTimer, outsideTimer;

  // A sibling can move any control on the page. Queue the read itself, not
  // its answer or the person's command. Repeated hints share one callback.
  function defer(refresh, key = refresh) {
    if (!pressed && !leaving) return false;
    due.set(key, refresh);
    return true;
  }

  function resume() {
    if (pressed || leaving || !due.size) return;
    const updates = Array.from(due.values());
    due.clear();
    updates.forEach(update => update());
  }

  // Layout can change without a refresh (fonts, scroll, resize). A label
  // activates its field. A replacement needs evidence of the same action:
  // a position or a reused "next" id alone cannot override a changed record.
  function action(target) {
    const hit = target.closest?.(
      "button, a[href], input, select, textarea, summary, label, " +
      "[role=button], [role=option], [role=gridcell], [role=tab], [data-dialog-open]"
    ) || target;
    const node = hit.control || hit;
    const records = Array.from(node.form?.querySelectorAll(
      'input[type=hidden][name$="_id"]:not([name=command_id]), ' +
      'input[type=hidden][name=action], input[type=hidden][name=intent]'
    ) || [], field => [field.name, field.value]);
    const key = JSON.stringify([node.tagName, node.id, node.name, node.href,
      // form.action itself can be shadowed by a named submit button.
      node.dataset?.value, node.dataset?.href, node.form?.attributes.action?.value,
      node.matches?.("button, input[type=submit]") && node.value, records]);
    return { node, key, identified: node.id || records.some(([name]) => name.endsWith("_id")) };
  }

  function release() {
    clearTimeout(releaseTimer);
    clearTimeout(outsideTimer);
    outsideTimer = null;
    if (origin) origin = null; // Expired: reject a late compatibility click.
    pressed = null;
    resume();
  }

  window.addEventListener("pointerdown", event => {
    if (event.button !== 0 || !event.isPrimary) return;
    origin = action(event.target);
    clearTimeout(releaseTimer);
    clearTimeout(outsideTimer);
    outsideTimer = null;
    pressed = event;
  }, true);

  window.addEventListener("pointerup", event => {
    if (event.pointerId !== pressed?.pointerId) return;
    // A tap can synthesize a delayed click. A release off the control
    // generates no click at all: bound only that missing tail.
    releaseTimer = setTimeout(release, 400);
  }, true);
  for (const type of ["pointerout", "pointerover", "pointermove"]) {
    window.addEventListener(type, event => {
      if (!pressed || pressed.pointerId !== event.pointerId) return;
      if (type === "pointerout" && event.relatedTarget) return;
      if (type === "pointerout" || !document.elementFromPoint(event.clientX, event.clientY)) {
        // Firefox may report zero buttons on exit and no release outside.
        // Allow a return still pressed, but never freeze the board indefinitely.
        if (!outsideTimer) outsideTimer = setTimeout(release, 5000);
        return;
      }
      // Only infer a missing release on re-entry. A focus scroll can send
      // pointerover with buttons=0 between children of a still-pressed link.
      if (!outsideTimer) return;
      clearTimeout(outsideTimer);
      outsideTimer = null;
      if (pressed.pointerType === "mouse" && !(event.buttons & 1)) release();
    });
  }
  window.addEventListener("contextmenu", event => {
    if (pressed?.pointerType !== "mouse" || !(event.buttons & 1)) release();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) release();
  });
  window.addEventListener("dragstart", event => {
    if (!event.defaultPrevented) release();
  });
  for (const type of ["blur", "pointercancel", "dragend"]) {
    window.addEventListener(type, release);
  }

  function stayed() {
    clearTimeout(navigationTimer);
    leaving = null;
    resume();
  }

  function navigate(event) {
    leaving = event;
    clearTimeout(navigationTimer);
    // A server download or a declined beforeunload need not fire any
    // completion event in this document. Don't strand a live board there.
    // Once dispatched, a POST survived removal of its form in all three engines.
    navigationTimer = setTimeout(stayed, 1500);
    setTimeout(() => {
      if (leaving === event && event.defaultPrevented) stayed();
    }, 0);
  }

  window.addEventListener("submit", navigate, true);
  window.addEventListener("click", event => {
    // Keyboard, assistive and scripted activation has no pointer click.
    if (origin !== undefined && event.isTrusted && event.detail) {
      const from = origin;
      origin = undefined;
      const to = action(event.target);
      if (!from || from.key !== to.key ||
          (from.node !== to.node && (from.node.isConnected || !from.identified))) {
        event.preventDefault();
        event.stopImmediatePropagation();
        release();
        return;
      }
    }
    const link = event.target.closest?.("a[href]:not([download])");
    if (link && (!link.target || link.target === "_self") &&
        !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      navigate(event);
    }
    if (pressed) {
      clearTimeout(releaseTimer);
      releaseTimer = setTimeout(release, 0);
    }
  }, true);
  window.addEventListener("hashchange", stayed);
  window.addEventListener("pageshow", event => {
    if (event.persisted) {
      release();
      stayed();
    }
  });

  function poll() {
    document.body.dispatchEvent(new CustomEvent("rt:poll"));
  }

  // Check before sending and again for a read already in flight. An authored
  // request can have the very same swap target; only its source distinguishes it.
  function automatic(event) {
    const { elt, requestConfig, shouldSwap } = event.detail;
    if (shouldSwap === false ||
        !(requestConfig?.elt || elt).matches('[hx-trigger*="rt:"]') || !defer(poll)) return;
    event.preventDefault();
    event.stopPropagation();
  }
  document.addEventListener("htmx:confirm", automatic, true);
  document.addEventListener("htmx:beforeSwap", automatic, true);
  return defer;
})();

function revealFocusInScrollRegion(event) {
  const target = event.target;
  if (!(target instanceof Element) || !target.closest(".table-scroll")) {
    return;
  }
  // Chromium leaves a partially visible control where it is; keep the whole
  // focused control and its ring inside the scroll region.
  target.scrollIntoView({ block: "nearest", inline: "nearest" });
}

function revealBlockStart(event) {
  const target = event.target;
  if (
    !(target instanceof HTMLElement) ||
    !target.matches("main [data-focus-error], main [tabindex]:focus-visible") ||
    target.matches("input, textarea, select, [contenteditable]")
  ) {
    return;
  }
  const root = getComputedStyle(document.documentElement);
  const top = parseFloat(root.scrollPaddingTop) || 0;
  const bottom = window.innerHeight - (parseFloat(root.scrollPaddingBottom) || 0);
  const box = target.getBoundingClientRect();
  // A long summary can exceed even the whole viewport. Keep its start in
  // the space between the patient and navigation bars, not its midpoint.
  if (box.height > bottom - top) {
    target.scrollIntoView({ block: "start", inline: "nearest" });
  }
}

function revealAboveBottomBar(target) {
  const root = getComputedStyle(document.documentElement);
  const padding = parseFloat(root.scrollPaddingBottom);
  if (
    !padding ||
    !(target instanceof Element) ||
    !target.closest(".nav-list, .shell-subnav, main, .site-footer")
  ) {
    return;
  }
  // Browsers scroll no further than the caret line of a text area, and some leave a
  // control that shows in part. Bring all of it above the phone's bottom bar, or into
  // a row that scrolls.
  target.scrollIntoView({ block: "nearest", inline: "nearest" });
  // The padding ends 1em above the bar (clinic-os-shell.css).
  const top = parseFloat(root.scrollPaddingTop) || 0;
  const bar = window.innerHeight - padding + parseFloat(root.fontSize);
  const box = target.getBoundingClientRect();
  if (box.top >= top && box.bottom <= bar) {
    return;
  }
  if (box.height <= bar - top) {
    window.scrollBy(0, box.top - top);
  } else if (!target.selectionEnd) {
    // Taller than the room: its first lines, or the line with the caret at the end of
    // a text. For a caret inside a text the browser's own scroll has done it.
    target.scrollIntoView({ block: "start", inline: "nearest" });
  } else if (target.selectionEnd === target.value.length) {
    target.scrollIntoView({ block: "end", inline: "nearest" });
  }
}

(function () {
  // document.open() clears listeners and replaces <html>, but keeps the global
  // scope. Install once per tree, not once per window.
  if (document.documentElement.authUIInstalled) return;
  document.documentElement.authUIInstalled = true;

  let tabIsDown = false;
  let pointerFocus = false;
  let reachedByTab = null;
  let revealFrame = 0;

  // Only for a Tab that went down in this page and moved its focus, at every repeat of a
  // held key and once more on release. Never for a click or a touch: a page that moves
  // under it loses it. Other keys, a screen reader's too, pass untouched.
  document.addEventListener("keydown", (event) => {
    pointerFocus = false;
    tabIsDown =
      event.key === "Tab" && !event.ctrlKey && !event.altKey && !event.metaKey;
  });
  document.addEventListener("focusin", (event) => {
    if (!pointerFocus) revealBlockStart(event);
    const target = tabIsDown ? event.target : null;
    reachedByTab = target;
    cancelAnimationFrame(revealFrame);
    if (target) {
      // The frame keeps its own target: a short press is over before it comes, and
      // Firefox scrolls to the caret only after that.
      revealFrame = requestAnimationFrame(() => revealAboveBottomBar(target));
    }
  });
  document.addEventListener("keyup", (event) => {
    if (event.key === "Tab") {
      revealAboveBottomBar(reachedByTab);
    }
    tabIsDown = false;
    reachedByTab = null;
  });
  document.addEventListener("pointerdown", () => {
    // Touch can focus on release. Keep the page still until the next key or swap.
    pointerFocus = true;
    cancelAnimationFrame(revealFrame);
    tabIsDown = false;
    reachedByTab = null;
  });

  document.addEventListener("DOMContentLoaded", () => focusAuthError(document));
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey || !(event.target instanceof Element)) return;
    const link = event.target.closest('[data-focus-error] a[href^="#"]');
    const field = link && document.getElementById(link.hash.slice(1));
    if (!field) return;
    // Keep the link in history without Firefox's fragment navigation
    // clearing focus on a date field (even on a second visit to the same id).
    event.preventDefault();
    if (location.hash !== link.hash) history.pushState(history.state, "", link.hash);
    field.focus();
  });
  document.addEventListener("focusin", revealFocusInScrollRegion);

  document.addEventListener("htmx:beforeRequest", (event) => {
    const form = authFormFor(event.detail.elt);
    if (form instanceof HTMLFormElement) {
      hideAuthNetworkNotice(form);
      setAuthBusy(form, true);
    }
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    const form = authFormFor(event.detail.elt);
    if (form instanceof HTMLFormElement) {
      setAuthBusy(form, false);
    }
  });

  // A request that never completed — refused, timed out or unreachable —
  // leaves the form disabled and the screen unchanged: say so and re-enable
  // the submit so the receptionist can retry deliberately.
  for (const eventName of ["htmx:sendError", "htmx:responseError", "htmx:timeout"]) {
    document.addEventListener(eventName, (event) => {
      const form = authFormFor(event.detail.elt);
      if (form instanceof HTMLFormElement) {
        setAuthBusy(form, false);
        showAuthNetworkNotice(form);
      }
    });
  }

  document.addEventListener("htmx:afterSwap", (event) => {
    pointerFocus = false;
    const root = event.detail.target;
    focusAuthError(root instanceof Element ? root : document);
  });

  document.addEventListener("htmx:afterSettle", (event) => {
    const target = event.detail.target;
    // For outerHTML the target is detached. WebKit and Firefox can focus the new
    // summary while still showing the old submit button's scroll position. Only these
    // panels: on a page that polls, every refresh would pull the reader back.
    if (["scheduling-booking", "scheduling-transition", "availability-shell",
         "availability-blocks"].includes(target?.id)) {
      const summary = document.getElementById(target.id)?.querySelector("[data-focus-error]");
      if (!pointerFocus && summary === document.activeElement) {
        summary.scrollIntoView({ block: "nearest" });
        revealAboveBottomBar(summary);
      }
    }
    if (!(target instanceof Element) || target.id !== "evaluation-workspace") return;
    const panel = document.getElementById("evaluation-workspace");
    if (!panel) return;
    const focus =
      panel.querySelector("[data-focus-error]") ||
      panel.querySelector("[data-evaluation-saved]") ||
      panel.querySelector("[data-evaluation-focus]");
    if (focus instanceof HTMLElement) focus.focus();
  });

  document.addEventListener("htmx:beforeSwap", (event) => {
    const form = authFormFor(event.detail.requestConfig?.elt);
    if (
      form instanceof HTMLFormElement &&
      form.hasAttribute("data-auth-errors") &&
      [400, 403, 409].includes(event.detail.xhr.status)
    ) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });
}());
