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
  for (const button of form.querySelectorAll('button[type="submit"]')) button.disabled = isBusy;
  if (document.getElementById("form-recovery")) {
    form.inert = isBusy;
    form.querySelectorAll("textarea, input:not([type=hidden])").forEach(field => {
      field.readOnly = isBusy;
    });
  }
}

function focusAuthError(root) {
  const errorSummary = root.querySelector("[data-focus-error]");
  if (errorSummary instanceof HTMLElement) {
    errorSummary.focus();
  }
}

function authNetworkNotice(form) {
  return form.querySelector("[data-network-error]");
}

function showAuthNetworkNotice(form, message) {
  const notice = authNetworkNotice(form);
  if (notice) {
    if (message) notice.textContent = message;
    notice.hidden = false;
    notice.focus();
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
      const notice = authNetworkNotice(form);
      if (notice) notice.hidden = true;
      setAuthBusy(form, true);
    }
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    const form = authFormFor(event.detail.elt);
    if (form instanceof HTMLFormElement) {
      setAuthBusy(form, false);
    }
  });

  for (const eventName of ["htmx:sendError", "htmx:responseError", "htmx:timeout"]) {
    document.addEventListener(eventName, (event) => {
      const form = authFormFor(event.detail.elt);
      if (form instanceof HTMLFormElement) {
        setAuthBusy(form, false);
        // A visit may be booked or changed although no answer came. These forms
        // say to check the agenda first; the page's general words do not.
        const own = form.closest("#scheduling-booking, #scheduling-transition");
        const words = own ? null : document.getElementById("form-recovery")?.dataset;
        showAuthNetworkNotice(form, event.detail.xhr?.status >= 500 ? words?.server : words?.offline);
      }
    });
  }

  document.addEventListener("htmx:afterSwap", (event) => {
    pointerFocus = false;
    const root = event.target instanceof HTMLFormElement ? event.target : event.detail.target;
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

// Only pages with the recovery template opt in. Never persist a draft or
// restore fields by URL: several different records share the same address.
(function () {
  const template = document.getElementById("form-recovery");
  if (!template) return;
  const words = template.dataset;
  const registration = "#patient-registration";
  const portal = '[data-portal-reply-form], [data-data-request-form="correction"]';
  const retryable = `${registration}, [data-conversation] form[data-auth-form], ${portal}`;
  const editors = `${retryable}, [data-branching-form]`;
  // Scheduling can report a denial, but must not replay a stale slot or arrival.
  const scheduling = "#scheduling-booking form, #scheduling-transition form, form[data-book-form], form[data-board-action], form[data-move-lifecycle], form[data-move-form]";
  const textField = 'textarea, input[type=text], input[type=date], input[type=email], input[type=tel], input[type=number]';
  const owner = words.formOwner;
  let stopped = false;
  const drafts = () => [...document.querySelectorAll("[data-edited]:enabled")].filter(field => field.value);

  // A whole edited field (including quick replies and pastes) is hers.
  // In a refused form every populated text field is already her draft.
  document.addEventListener("input", event => {
    const field = event.target;
    if (!field.form?.matches(editors) ||
        !(field.matches(textField) || field.form.matches(registration) && field.matches("select")) ||
        field.autocomplete === "one-time-code") return;
    field.dataset.edited = "";
  });

  document.addEventListener("htmx:beforeSwap", event => {
    const swap = event.detail;
    const form = swap.requestConfig?.elt;
    // Portal sends return the whole freshly authorized page, not a redirect.
    if (form?.matches(`${portal}, [data-retry-portal]`)) {
      if (swap.xhr.status !== 200) return;
      const page = new DOMParser().parseFromString(swap.serverResponse, "text/html");
      if (page.getElementById("form-recovery")?.dataset.formOwner !== owner ||
          !page.querySelector("[data-portal-reply-sent], [data-request-sent]")) {
        event.preventDefault();
        if (stopped) document.querySelector("[role=status]").textContent = words.unconfirmed;
        else showAuthNetworkNotice(form, words.unconfirmed);
        return;
      }
      stopped = false;
      document.body.className = page.body.className;
      return;
    }
    const retry = form?.matches("[data-retry-registration]");
    if ((!retry && !form?.matches(editors)) || swap.xhr.status !== 200) return;
    const page = new DOMParser().parseFromString(swap.serverResponse, "text/html");
    if (form.matches("[data-branching-form]") && page.querySelector(".feedback--success")) return;
    if (retry || form.matches(registration)) {
      // The duplicate warning contains its own forms and submitters associated
      // with the editor. Keep them as siblings: never nest them inside it.
      const panel = page.getElementById("patient-create-panel");
      const editor = panel?.querySelector(registration);
      if (!editor || !panel.querySelector("[data-focus-error], #patient-registration-review") ||
          editor.elements.namedItem("idempotency_key")?.value !== swap.requestConfig.formData.get("idempotency_key") ||
          page.getElementById("form-recovery")?.dataset.formOwner !== owner) {
        event.preventDefault();
        if (retry) document.querySelector("[role=status]").textContent = words.unconfirmed;
        else endAccess(form);
        return;
      }
      for (const field of editor.querySelectorAll(`${textField}, select`)) {
        if (field.value && (!field.matches("select") || field.selectedIndex > 0 ||
            form.elements?.namedItem(field.name)?.hasAttribute("data-edited"))) field.dataset.edited = "";
      }
      if (retry) {
        // Restore only the freshly authorized response, not the old workspace.
        stopped = false;
        document.title = page.title;
        document.body.className = page.body.className;
        page.body.querySelectorAll("script").forEach(script => script.remove());
        swap.serverResponse = page.body.innerHTML;
      } else {
        swap.serverResponse = panel.outerHTML;
      }
      return;
    }
    const next = page.getElementById(form.id);
    const error = page.querySelector("[data-focus-error]");
    const record = form.querySelector("[name=conversation_id], [name=response_id], [name=idempotency_key]");
    if (!error || !record || next?.elements?.namedItem(record.name)?.value !== record.value) {
      event.preventDefault();
      const closed = record?.name === "conversation_id" &&
        page.querySelector(".messages-shell")?.dataset.conversation === record.value &&
        page.querySelector('[data-thread-state="closed"]');
      endAccess(form, null, null, closed && words.conversationChanged);
      return;
    }
    next.prepend(error);
    for (const field of next.querySelectorAll(textField)) {
      if (field.value && field.autocomplete !== "one-time-code") field.dataset.edited = "";
    }
    swap.target = form;
    swap.swapOverride = "outerHTML";
    swap.serverResponse = next.outerHTML;
  });

  function endAccess(form, command, changed, heading) {
    if (stopped) return;
    stopped = true;
    const main = template.content.firstElementChild.cloneNode(true);
    const section = main.querySelector("section");
    const row = section.querySelector("template");
    const status = main.querySelector("[role=status]");
    for (const field of drafts()) {
      const copy = row.content.firstElementChild.cloneNode(true);
      const label = copy.querySelector("label");
      label.textContent = field.form.matches("[data-branching-form]")
        ? `${words.answer} ${[...field.form.querySelectorAll("[data-question-id]")].indexOf(field.closest("[data-question-id]")) + 1}`
        : field.labels[0].textContent;
      const area = copy.querySelector("textarea");
      label.htmlFor = area.id = `recovered-${section.childElementCount}`;
      area.value = field.selectedOptions?.[0]?.textContent ?? field.value;
      area.dataset.edited = field.form === form ? "sending" : "";
      copy.querySelector("button").addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(area.value);
          status.textContent = words.copied;
        } catch {
          area.focus();
          area.select();
          status.textContent = words.select;
        }
      });
      row.before(copy);
      section.hidden = false;
    }
    if (heading) main.querySelector("h2").textContent = heading;
    // A questionnaire that is only behind has a session: no new code, a way back.
    const behind = heading && form.matches("[data-branching-form]");
    main.querySelectorAll(behind ? "[data-ended]" : "[data-behind]").forEach(part => part.remove());
    if (!command) main.querySelector("[data-retry-form]")?.remove();
    document.body.replaceChildren(main);
    document.body.className = "";
    document.title = main.querySelector("h2").textContent;
    main.querySelector("h2").focus();
    if (changed) status.textContent = words.changed;
    if (command && form.matches(retryable)) offerRetry(main, status, command, form);
  }

  function denied(status, redirect) {
    return [401, 403, 404].includes(status) || redirect?.startsWith("/auth/");
  }

  // Signing in mends an ended session, not a lost role or a changed person.
  // A staff refusal can be only an old token: ask where the page leads now.
  async function hintSignIn(form, answer) {
    const hint = document.querySelector("[data-retry-hint]");
    if (form.matches(portal)) {
      hint.hidden = !answer.includes('data-patient-gate="required"');
      return;
    }
    try {
      const check = await fetch(location.pathname, {
        cache: "no-store", redirect: "manual", headers: {"X-Form-Owner": owner}
      });
      hint.hidden = check.type !== "opaqueredirect" &&
        (check.status !== 403 || check.headers.has("X-Form-Changed"));
    } catch { /* Offline: a retry says so. */ }
  }

  function offerRetry(main, status, command, form) {
    const retry = main.querySelector("[data-retry-form]");
    if (form.matches(portal)) retry.dataset.retryPortal = "";
    if (form.matches(registration)) {
      retry.dataset.retryRegistration = "";
      // A retry may recheck the details, never replay an earlier override or
      // treat an old review of an empty match set as permission to save.
      if (command.has("duplicate_review") || command.has("confirm_duplicate")) {
        command.delete("confirm_duplicate");
        command.set("duplicate_review", "");
      }
    }
    retry.dataset.receipt = form.dataset.receipt || words.sent;
    retry.hidden = false;
    retry.addEventListener("click", async () => {
      retry.disabled = true;
      status.textContent = "";
      try {
        const check = await fetch(location.pathname, {
          cache: "no-store", redirect: "manual", headers: {"X-Form-Owner": owner}
        });
        const token = check.headers.get("X-CSRFToken");
        if (token || check.headers.has("X-Form-Changed"))
          document.querySelector("[data-retry-hint]").hidden = true;
        if (check.status !== 204 || !token) {
          status.textContent = check.status >= 500 ? words.server :
            check.headers.has("X-Form-Changed") ? words.changed : document.title;
          return;
        }
        command.set("csrfmiddlewaretoken", token);
        await window.htmx.ajax("POST", location.pathname, {
          source: retry, target: document.body, values: command
        });
      } catch {
        status.textContent = words.offline;
      } finally {
        retry.disabled = false;
      }
    });
  }

  // The external quick-reply buttons submit this same form to prefill it
  // natively. Only a deliberate send goes through the shared HTMX lifecycle.
  document.addEventListener("submit", event => {
    if (event.target.id !== "free-reply" || !window.htmx ||
        event.submitter?.name === "quick_reply_id") return;
    event.preventDefault();
    window.htmx.trigger(event.target, "send-reply");
  });

  window.addEventListener("beforeunload", event => {
    if (unsaved() || (stopped || owner) && drafts().length) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
  window.addEventListener("pagehide", () => {
    if (stopped) document.body.replaceChildren();
  });

  document.addEventListener("htmx:configRequest", event => {
    const {elt, headers, formData, triggeringEvent} = event.detail;
    if (elt.matches(`${retryable}, [data-retry-form]`)) headers["X-Form-Owner"] = owner;
    if (elt.matches("[data-branching-form]")) {
      const button = triggeringEvent.submitter || elt.querySelector("button");
      formData.set(button.name, button.value);
    }
  });

  document.addEventListener("htmx:beforeOnLoad", event => {
    const {xhr, elt} = event.detail;
    const retry = elt.matches("[data-retry-form]");
    if (!retry && !elt.matches(`${editors}, #thread-region, ${scheduling}`)) return;
    const redirect = xhr.getResponseHeader("HX-Redirect");
    const command = event.detail.requestConfig.formData;
    if (stopped && !retry) return event.preventDefault();
    if (denied(xhr.status, redirect) ||
        new URL(xhr.responseURL, location.href).pathname.startsWith("/auth/")) {
      event.preventDefault();
      const changed = xhr.getResponseHeader("X-Form-Changed");
      if (retry) {
        document.querySelector("[role=status]").textContent = changed ? words.changed : document.title;
      } else {
        endAccess(elt, command, changed);
        if (elt.matches(retryable)) hintSignIn(elt, xhr.responseText);
      }
    } else if (retry && !redirect) {
      if (xhr.status === 200 && elt.matches("[data-retry-registration], [data-retry-portal]")) return;
      event.preventDefault();
      document.querySelector("[role=status]").textContent = xhr.status >= 500 ? words.server : words.unconfirmed;
    } else if (redirect && xhr.status === 204) {
      const receipt = elt.dataset.receipt || words.sent;
      if (retry) {
        document.querySelectorAll('[data-edited="sending"]').forEach(area => area.parentElement.remove());
        if (!drafts().length) return;
        event.preventDefault();
        elt.remove();
        document.querySelector("h2").remove();
        document.title = document.querySelector("[role=status]").textContent = receipt;
      } else {
        elt.querySelectorAll("[data-edited]").forEach(field => field.removeAttribute("data-edited"));
        if (!drafts().length) return;
        event.preventDefault();
        elt.querySelector("[data-focus-error]")?.remove();
        elt.querySelectorAll("textarea, input[type=text]").forEach(field => { field.value = ""; });
        elt.elements.command_id.value = crypto.randomUUID();
        elt.querySelector("[data-receipt-text]").textContent = receipt;
      }
    }
  });

  let unsaved = () => false;
  let saveOnHide;
  let asked = false;
  window.addEventListener("pagehide", () => saveOnHide?.());
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) saveOnHide?.();
  });
  function questionnaire() {
    const form = document.querySelector("[data-branching-form]");
    if (!form || form.dataset.draftReady) return;
    form.dataset.draftReady = "true";
    const save = form.querySelector('button[value="save"]');
    const revision = form.elements.namedItem("revision");
    const status = document.querySelector("[data-draft-status]");
    const draft = status.textContent;
    const error = authNetworkNotice(form);
    document.querySelector("[data-draft-hint]").hidden = false;
    function answers() {
      return JSON.stringify([...new FormData(form)].filter(([name]) =>
        name.startsWith("q_") || name.startsWith("confirm_q_")));
    }
    let saved = form.hasAttribute("data-unsaved") ? null : answers();
    let edited = false;
    let pending = null;
    let pressingSubmit = false;
    const dirty = () => saved === null || edited && (saved !== answers() || form.matches(":invalid"));
    unsaved = () => form.isConnected && (pending || dirty());
    form.addEventListener("input", () => {
      edited = true;
      status.textContent = draft;
      error.hidden = true;
    });
    async function write(keepalive) {
      const snapshot = answers();
      let failure = words.offline;
      try {
        const response = await fetch(location.pathname, {
          method: "POST", body: new FormData(form, save), cache: "no-store",
          headers: {"X-Draft-Save": "1"}, redirect: "manual", keepalive
        });
        if (denied(response.status) || response.type === "opaqueredirect") {
          endAccess(form);
          return false;
        }
        failure = response.status >= 500 ? words.server : words.unconfirmed;
        const receipt = await response.json();
        if (receipt.changed) {
          endAccess(form, null, null, receipt.changed);
          return false;
        }
        if (!response.ok || receipt.revision !== Number(revision.value) + 1) throw new Error(failure);
        document.querySelector("[data-revision]").textContent = revision.value = receipt.revision;
        saved = snapshot;
        error.hidden = true;
        if (!dirty()) status.textContent = status.dataset.saved;
        return true;
      } catch {
        error.textContent = failure;
        error.hidden = false;
        return false;
      }
    }

    async function flush(keepalive = false) {
      if (pending && !await pending) return false;
      if (stopped || !form.isConnected || form.inert || !dirty() || !edited) return false;
      if (form.matches(":invalid")) {
        error.textContent = words.unconfirmed;
        error.hidden = false;
        return false;
      }
      if (!pending) pending = write(keepalive).finally(() => { pending = null; });
      return pending;
    }
    saveOnHide = () => flush(true);

    // A reload or Back can show the draft from before the last page saved it.
    // Ask once; what has been typed here meanwhile always stays. The mark that
    // tells makes Chromium come back to the list of forms, which is current too.
    async function reread() {
      const id = form.elements.namedItem("response_id").value;
      const open = [...document.querySelectorAll('button[value="open"]')].find(button =>
        button.form.elements.namedItem("response_id").value === id);
      const body = new FormData(open.form, open);
      const response = await fetch(location.pathname, {method: "POST", body, cache: "no-store", redirect: "manual"});
      const page = await response.text();
      const panel = "[data-template-version]";
      if (response.ok && !edited && form.isConnected)
        window.htmx.swap(form.closest(panel), page, {swapStyle: "outerHTML"}, {select: panel});
    }
    if (!asked && history.state?.draftShown && saved !== null) reread().catch(() => {});
    asked = true;
    history.replaceState({...history.state, draftShown: true}, "");

    // Safari doesn't focus a pressed button. Explicit actions own that blur.
    form.addEventListener("pointerdown", event => {
      pressingSubmit = event.target.closest("button")?.form === form;
    }, true);
    form.addEventListener("pointerup", () => { pressingSubmit = false; });
    form.addEventListener("focusout", event => {
      if (pressingSubmit || event.relatedTarget?.form === form &&
          event.relatedTarget.matches("button")) return;
      if (event.target.closest("[data-question-id]")) flush();
    });
    form.addEventListener("htmx:confirm", event => {
      if (!pending) return;
      event.preventDefault();
      setAuthBusy(form, true);
      pending.then(() => { if (!stopped) event.detail.issueRequest(); });
    });
    form.closest("main").addEventListener("click", async event => {
      const link = event.target.closest('a[href]:not([href^="#"])');
      if (!form.isConnected || !link || event.defaultPrevented || event.button || event.ctrlKey ||
          event.shiftKey || event.metaKey || event.altKey || link.target ||
          !edited || !unsaved()) return;
      event.preventDefault();
      await flush();
      if (!stopped) location.assign(link.href);
    });
  }
  document.addEventListener("DOMContentLoaded", questionnaire);
  document.addEventListener("htmx:afterSwap", questionnaire);
}());
