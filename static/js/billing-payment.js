"use strict";

// Payment screens: an accessible clipboard copy for the PIX text, and an
// honest report when a bounded status refresh cannot reach the server. No
// state is ever decided here: the server owns the payment state, and a failed
// refresh only says the screen may be out of date.

(() => {
  // A repeated script load must not reset an outstanding send or add listeners.
  if (document.documentElement.hasAttribute("data-payment-installed")) return;
  document.documentElement.setAttribute("data-payment-installed", "");

  const COPY_OK = "Código copiado.";
  const COPY_FAILED = "Não foi possível copiar automaticamente. Selecione o código acima e copie.";
  const OFFLINE_SELECTOR = "[data-offline]";
  const SEND_LIMIT_MS = 60000;

  function statusRegion() {
    return document.getElementById("payment-status");
  }

  function revealCopyButtons(root) {
    const canCopy =
      typeof navigator !== "undefined" &&
      navigator.clipboard !== undefined &&
      typeof navigator.clipboard.writeText === "function";
    if (!canCopy) {
      return;
    }
    root.querySelectorAll("[data-copy]").forEach((button) => {
      if (button instanceof HTMLElement) {
        button.hidden = false;
      }
    });
  }

  function reportCopy(button, message) {
    const status = document.getElementById(
      button.getAttribute("aria-describedby") || "",
    );
    if (status instanceof HTMLElement) {
      status.textContent = message;
    }
  }

  function selectCode(code) {
    const selection = window.getSelection();
    if (!selection) {
      return;
    }
    const range = document.createRange();
    range.selectNodeContents(code);
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function copyCode(button) {
    const code = document.getElementById(button.dataset.copy || "");
    if (!(code instanceof HTMLElement)) {
      return;
    }
    const text = code.textContent || "";
    navigator.clipboard.writeText(text).then(
      () => reportCopy(button, COPY_OK),
      () => {
        selectCode(code);
        reportCopy(button, COPY_FAILED);
      },
    );
  }

  function showOffline(isOffline) {
    const region = statusRegion();
    if (!region) {
      return;
    }
    const notice = region.querySelector(OFFLINE_SELECTOR);
    if (notice instanceof HTMLElement) {
      setLiveNotice(notice, isOffline);
    }
  }

  function isStatusRequest(event) {
    const element = event.detail ? event.detail.elt : null;
    const region = statusRegion();
    return (
      element instanceof Element && region !== null && region.contains(element)
    );
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    const button =
      target instanceof Element ? target.closest("[data-copy]") : null;
    if (button instanceof HTMLElement) {
      copyCode(button);
    }
  });

  document.addEventListener("DOMContentLoaded", () => revealCopyButtons(document));

  document.addEventListener("htmx:load", (event) => {
    const root = event.detail.elt;
    if (root instanceof Element) {
      revealCopyButtons(root);
    }
  });

  // Once a person has sent a form of this page, the next page is the answer, and
  // no refresh changes this one: it would report their own payment as news. A
  // browser never tells a page that its send failed or was stopped. So refreshing
  // goes on when the page is shown again, and after a minute at the latest.
  let sending = false;
  let hasSent = false;
  let sendTimer = 0;

  function refreshAgain() {
    if (!sending) {
      return;
    }
    sending = false;
    clearTimeout(sendTimer);
    refreshStatus();
  }

  function refreshStatus() {
    if (sending || deferLiveRefresh(refreshStatus)) return;
    const next = statusRegion()?.querySelector("[data-poll]");
    if (next) {
      htmx.ajax("GET", next.getAttribute("hx-get"), {
        source: next,
        target: "#payment-status",
        swap: "innerHTML",
      });
    }
  }

  document.addEventListener("submit", (event) => {
    if (!event.defaultPrevented) {
      sending = true;
      hasSent = true;
      clearTimeout(sendTimer);
      sendTimer = setTimeout(refreshAgain, SEND_LIMIT_MS);
    }
  });

  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      refreshAgain();
    }
  });

  document.addEventListener("htmx:confirm", (event) => {
    if (isStatusRequest(event) && (sending || deferLiveRefresh(refreshStatus))) {
      event.preventDefault();
    }
  });

  // HTMX removes its request class even when a swap waits. Keep the progress
  // text steady through the press, including on a network failure.
  function paymentProgress() {
    const region = statusRegion();
    if (region && !deferLiveRefresh(paymentProgress)) {
      region.setAttribute("aria-busy", String(region.classList.contains("htmx-request")));
    }
  }
  document.addEventListener("htmx:beforeSend", paymentProgress);
  document.addEventListener("htmx:afterRequest", paymentProgress);

  // A refresh that never reached the server, or that the server refused, stops
  // the bounded chain: say so instead of leaving a stale screen looking live.
  for (const eventName of ["htmx:sendError", "htmx:responseError", "htmx:timeout"]) {
    document.addEventListener(eventName, (event) => {
      if (!sending && isStatusRequest(event)) {
        showOffline(true);
      }
    });
  }

  // What a refresh must not take from a person: the focus and the place on the
  // page. htmx restores the focus of an element it replaced. An element it kept
  // (hx-preserve) can lose the focus on the way, and one below the region moves
  // when the region grows or shrinks. When the focused control itself is gone,
  // because the charge ended on another screen, the state says what happened.
  let held = null;
  let heldTop = 0;

  document.addEventListener("htmx:beforeSwap", (event) => {
    // Fetch the current status at the same server-issued attempt. The normal
    // swap handles focus and any out-of-band changes together.
    if (isStatusRequest(event) &&
        (sending || (event.detail.shouldSwap && deferLiveRefresh(refreshStatus)))) {
      event.preventDefault();
      return;
    }
    held = document.activeElement;
    heldTop = held ? held.getBoundingClientRect().top : 0;
  });

  document.addEventListener("htmx:afterSwap", () => {
    const region = statusRegion();
    const element = held;
    held = null;
    // The answer to this page's own send may be lost. Then the state and the
    // receipt speak for themselves: nothing here knows on which screen it was.
    if (hasSent) {
      region?.querySelector("[data-ended]")?.remove();
    }
    if (!region || !(element instanceof HTMLElement) || element === document.body) {
      return;
    }
    if (!element.isConnected) {
      if (document.activeElement === document.body) {
        // WebKit does not scroll to what a script focuses in the middle of a swap.
        const state = region.querySelector("[data-ended]") || region;
        state.focus({ preventScroll: true });
        // The patient's page has no such place: there nothing moves.
        if (state === document.activeElement) {
          state.scrollIntoView({ block: "center" });
        }
      }
      return;
    }
    if (element !== document.activeElement) {
      element.focus({ preventScroll: true });
    }
    window.scrollBy(0, element.getBoundingClientRect().top - heldTop);
  });

  // After a successful swap the requesting element is gone; the swap target is
  // the status region itself, so a completed refresh clears the stale warning.
  document.addEventListener("htmx:afterSwap", (event) => {
    const target = event.detail ? event.detail.target : null;
    const region = statusRegion();
    if (
      target instanceof Element &&
      region !== null &&
      (target === region || region.contains(target))
    ) {
      showOffline(false);
    }
  });
})();
