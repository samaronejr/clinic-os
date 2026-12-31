/* Server autosave for the SOAP draft (plan item 27, ADR-004, SD-8a).
   Replaces ehr-draft.js. The script only reports state: the server decides
   every outcome, and the status says "saved" only after the server has
   acknowledged the save with its revision. Clinical text is never written to
   browser storage or history state; it lives in the form fields and in the
   one request in flight.

   One autosave command per pause in typing (1.5 s). A command keeps its
   editor_command_id until the server acknowledges it: a dropped response or
   an offline period retries the same command, so the server's receipt makes
   the retry a replay and the revision moves once. States (data-state):
   saved, saving, unsaved, retrying, conflict, locked-by-other, error.
   patient-context.js reads that attribute and decides from it what may
   leave the note or end it. Nothing waits here to end a note.
   Once the browser has taken the form or an ending, the fields take no more
   words until the next page: they would be in no version.
   The server lets one page save at a time. The page that answers the form goes
   on as this one's editor, and a page that is left says so, which gives the
   editing back. Without that word it ends two minutes after the last save.
   A page restored from the back-forward cache is marked unconfirmed.
   Without JavaScript the form still posts natively. */
(function () {
  "use strict";

  var DEBOUNCE_MS = 1500;
  var RETRY_FIRST_MS = 1500;
  var RETRY_MAX_MS = 30000;
  var LOCK_RETRY_MS = 20000;
  var FIELDS = ["subjective", "objective", "assessment", "plan"];

  function newId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    var bytes = window.crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    var hex = Array.prototype.map.call(bytes, function (b) {
      return (b + 0x100).toString(16).slice(1);
    }).join("");
    return hex.slice(0, 8) + "-" + hex.slice(8, 12) + "-" + hex.slice(12, 16) +
      "-" + hex.slice(16, 20) + "-" + hex.slice(20);
  }

  function enhance() {
    var form = document.getElementById("soap-form");
    var status = document.getElementById("save-state");
    if (!form || !status || !form.getAttribute("data-autosave") ||
        form.getAttribute("data-enhanced")) {
      return;
    }
    form.setAttribute("data-enhanced", "true");

    var url = form.getAttribute("data-autosave");
    var clinic = form.getAttribute("data-clinic");
    var csrf = form.querySelector('[name="csrfmiddlewaretoken"]');
    var versionInput = form.querySelector('[name="version_id"]');
    var revisionInput = form.querySelector('[name="revision"]');
    var sessionInput = form.querySelector('[name="editor_session"]');
    var conflictPanel = document.getElementById("conflict-panel");
    var lockPanel = document.getElementById("lock-panel");
    var finalizeForm = document.getElementById("finalize-form");

    var debounce = null;
    var retryTimer = null;
    var lockTimer = null;
    var retryDelay = 0;
    var pending = null;      // the unacknowledged command, resent unchanged
    var inFlight = false;
    var dirty = false;       // edits not yet part of any command
    var blocked = null;      // "conflict" | "locked" | "denied" | "closed" | "handed-over"
    var handoverWanted = false;
    var savePressed = null;  // the save button, pressed while a request was in flight
    var leaving = false;     // the browser has taken the form, or an ending
    var handedOn = false;    // the page that answers the form goes on with it

    function text(key) {
      return status.getAttribute("data-text-" + key) || "";
    }

    // The message takes one line or more, so each save would push what follows it down
    // and up again. What a person has in hand stays where it is. Whole pixels, and only if
    // it moved: WebKit drops the fraction, and there any call stops a scroll under way.
    function setState(state, message) {
      var held = document.activeElement;
      var before = held.getBoundingClientRect();
      status.setAttribute("data-state", state);
      status.textContent = message;
      status.classList.toggle("feedback--error", state !== "saved" && state !== "saving");
      status.classList.toggle("feedback--success", state === "saved");
      var moved = Math.round(held.getBoundingClientRect().top - before.top);
      if (moved && before.bottom > 0 && before.top < window.innerHeight) {
        window.scrollBy(0, moved);
      }
    }

    function revisionInputs() {
      return document.querySelectorAll('#soap-form [name="revision"], #finalize-form [name="revision"]');
    }

    function sections() {
      var result = {};
      FIELDS.forEach(function (field) {
        result[field] = form.elements[field].value;
      });
      return result;
    }

    function closeFields(closed) {
      FIELDS.forEach(function (field) { form.elements[field].readOnly = closed; });
    }

    function clearTimers() {
      window.clearTimeout(debounce);
      window.clearTimeout(retryTimer);
      window.clearTimeout(lockTimer);
    }

    function command(handover) {
      return {
        clinic_id: clinic,
        version_id: versionInput.value,
        expected_revision: Number(revisionInput.value),
        editor_command_id: newId(),
        editor_session: sessionInput.value,
        sections: sections(),
        handover: handover
      };
    }

    function flush() {
      window.clearTimeout(debounce);
      if (leaving || inFlight || blocked === "conflict" || blocked === "closed" ||
          blocked === "handed-over") {
        return;
      }
      if (!pending) {
        if (!dirty && blocked !== "locked") {
          return;
        }
        pending = command(handoverWanted);
        dirty = false;
      }
      send();
    }

    function send() {
      window.clearTimeout(retryTimer);
      inFlight = true;
      if (retryDelay === 0 && blocked !== "locked") {
        setState("saving", text("saving"));
      }
      var sent = pending;
      window.fetch(url, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "Accept": "application/json",
          "Content-Type": "application/json",
          "X-CSRFToken": csrf ? csrf.value : ""
        },
        body: JSON.stringify(sent)
      }).then(function (response) {
        return response.json().then(function (data) {
          return { status: response.status, data: data };
        }, function () {
          return { status: response.status, data: null };
        });
      }).then(function (reply) {
        handle(reply.status, reply.data || {}, sent);
      }, function () {
        failed(sent);
      });
    }

    function failed(sent) {
      inFlight = false;
      savePressed = null;
      if (leaving || pending !== sent) {
        return;
      }
      // The save may or may not have reached the server: resend the same
      // command so the server's receipt turns a duplicate into a replay.
      setState("retrying", text("retrying"));
      retryDelay = Math.min(Math.max(retryDelay * 2, RETRY_FIRST_MS), RETRY_MAX_MS);
      retryTimer = window.setTimeout(send, retryDelay);
    }

    function showRevision(revision) {
      revisionInputs().forEach(function (input) {
        input.value = String(revision);
      });
      var header = document.querySelector("[data-saved-revision]");
      if (header) {
        header.textContent = String(revision);
      }
      var panel = form.closest("[data-revision]");
      if (panel) {
        panel.setAttribute("data-revision", String(revision));
      }
    }

    function acknowledged(data) {
      showRevision(data.revision);
      var time = String(data.saved_at || "").slice(11, 16);
      setState("saved", text("saved").replace("__TIME__", time).replace("__N__", String(data.revision)));
      if (data.lock === "handed_over") {
        blocked = "handed-over";
        savePressed = null;
        closeFields(true);
        showLock(text("handed-over"));
        return;
      }
      blocked = null;
      handoverWanted = false;
      if (lockPanel) {
        lockPanel.hidden = true;
      }
      if (savePressed) {
        var button = savePressed;
        savePressed = null;
        form.requestSubmit(button);
        return;
      }
      if (dirty) {
        // Text typed during the save is newer than this revision.
        setState("unsaved", text("unsaved"));
        debounce = window.setTimeout(flush, DEBOUNCE_MS);
      }
    }

    function handle(code, data, sent) {
      inFlight = false;
      if (leaving || pending !== sent) {
        return;
      }
      if (code >= 500 || code === 429) {
        failed(sent);
        return;
      }
      pending = null;
      retryDelay = 0;
      if (code === 200) {
        acknowledged(data);
        return;
      }
      savePressed = null;
      if (code === 409 && typeof data.current_revision === "number") {
        showConflict(data);
        return;
      }
      if (code === 423) {
        // Nothing was written; the text stays here, unsaved.
        dirty = true;
        blocked = "locked";
        showLock(data.code === "handover_requested" ? text("handover") : text("locked"));
        window.clearTimeout(lockTimer);
        lockTimer = window.setTimeout(flush, LOCK_RETRY_MS);
        return;
      }
      dirty = true;
      // Signed out, or no draft any more: the server has no page that would show these words.
      blocked = code === 401 || code === 403 || code === 412 ? "denied" : "closed";
      setState("error", code === 412 ? text("closed") : text("error"));
    }

    function showLock(message) {
      // The status line carries the message; the panel only offers the
      // handover request, once, while another tab holds the lock.
      setState("locked-by-other", message);
      if (lockPanel) {
        lockPanel.hidden = blocked !== "locked" || handoverWanted;
      }
    }

    function element(tag, className, content) {
      var node = document.createElement(tag);
      if (className) {
        node.className = className;
      }
      if (content !== undefined) {
        node.textContent = content;
      }
      return node;
    }

    function diffFigure(section, revision) {
      var label = conflictPanel.getAttribute("data-label-" + section.section) || section.section;
      var id = "conflict-" + section.section;
      var added = 0;
      var removed = 0;
      var list = element("ol", "diff-lines");
      section.lines.forEach(function (line) {
        var item = element("li", "diff-line diff-line--" + line.kind);
        var marker = element("span", "diff-marker", line.kind === "added" ? "+" : line.kind === "removed" ? "\u2212" : " ");
        marker.setAttribute("aria-hidden", "true");
        var body = element("span");
        if (line.kind === "added" || line.kind === "removed") {
          added += line.kind === "added" ? 1 : 0;
          removed += line.kind === "removed" ? 1 : 0;
          body.appendChild(element("span", "visually-hidden",
            conflictPanel.getAttribute(line.kind === "added" ? "data-text-added" : "data-text-removed") + " "));
          body.appendChild(element(line.kind === "added" ? "ins" : "del", "", line.text));
        } else {
          body.textContent = line.text;
        }
        item.appendChild(marker);
        item.appendChild(body);
        list.appendChild(item);
      });
      var figure = element("figure", "diff");
      figure.id = id;
      figure.setAttribute("aria-labelledby", id + "-caption");
      var caption = element("figcaption", "diff-caption");
      caption.id = id + "-caption";
      caption.appendChild(element("strong", "", conflictPanel.getAttribute("data-text-title")
        .replace("__SECTION__", label).replace("__N__", String(revision))));
      caption.appendChild(element("span", "diff-summary", conflictPanel.getAttribute("data-text-summary")
        .replace("__ADDED__", String(added)).replace("__REMOVED__", String(removed))));
      figure.appendChild(caption);
      figure.appendChild(list);
      return figure;
    }

    function showConflict(data) {
      blocked = "conflict";
      dirty = true;
      handoverWanted = false;
      if (lockPanel) {
        lockPanel.hidden = true;
      }
      var container = conflictPanel.querySelector("[data-conflict-sections]");
      container.textContent = "";
      data.diff.forEach(function (section) {
        var label = conflictPanel.getAttribute("data-label-" + section.section) || section.section;
        var wrap = element("div", "ehr-conflict-section");
        wrap.setAttribute("data-conflict-section", section.section);
        wrap.appendChild(diffFigure(section, data.current_revision));
        var theirs = element("textarea");
        theirs.hidden = true;
        theirs.tabIndex = -1;
        theirs.setAttribute("aria-hidden", "true");
        theirs.setAttribute("data-theirs", section.section);
        theirs.setAttribute("autocomplete", "off");
        theirs.defaultValue = section.theirs;
        wrap.appendChild(theirs);
        var use = element("button", "button button--secondary",
          conflictPanel.getAttribute("data-text-use-saved").replace("__SECTION__", label));
        use.type = "button";
        use.setAttribute("data-use-saved", section.section);
        var actions = element("div", "actions");
        actions.appendChild(use);
        wrap.appendChild(actions);
        container.appendChild(wrap);
      });
      conflictPanel.querySelector("[data-merge-revision]").value = String(data.current_revision);
      conflictPanel.hidden = false;
      wireConflict();
      setState("conflict", text("conflict"));
      var heading = conflictPanel.querySelector("#conflict-title");
      if (heading) {
        heading.focus();
        if (document.activeElement !== heading) {
          // A question stands open in front of it.
          document.addEventListener("close", function () { heading.focus(); }, { capture: true, once: true });
        }
      }
    }

    function wireConflict() {
      if (!conflictPanel) {
        return;
      }
      conflictPanel.querySelectorAll("[data-use-saved]").forEach(function (button) {
        button.hidden = false;
      });
    }

    function merge() {
      var revision = conflictPanel.querySelector("[data-merge-revision]").value;
      showRevision(revision);
      conflictPanel.hidden = true;
      blocked = null;
      dirty = true;
      pending = null;
      flush();
    }

    form.addEventListener("input", function (event) {
      if (!event.target.name || FIELDS.indexOf(event.target.name) < 0) {
        return;
      }
      dirty = true;
      if (blocked === null && !inFlight && !pending) {
        setState("unsaved", text("unsaved"));
      }
      if (blocked === null || blocked === "locked") {
        window.clearTimeout(debounce);
        debounce = window.setTimeout(flush, DEBOUNCE_MS);
      }
    });

    document.addEventListener("click", function (event) {
      var target = event.target.closest ? event.target.closest("[data-use-saved], [data-request-handover]") : null;
      if (!target || leaving) {
        return;
      }
      if (target.hasAttribute("data-request-handover")) {
        handoverWanted = true;
        if (lockPanel) {
          lockPanel.hidden = true;
        }
        window.clearTimeout(lockTimer);
        flush();
        return;
      }
      var key = target.getAttribute("data-use-saved");
      var theirs = conflictPanel.querySelector('[data-theirs="' + key + '"]');
      if (theirs && form.elements[key]) {
        form.elements[key].value = theirs.value;
        // An edit like any other: the guard below has to know this text.
        form.elements[key].dispatchEvent(new Event("input", { bubbles: true }));
        form.elements[key].focus();
      }
    });

    // The page is here after all, after Back or after the browser's own Stop. What the
    // server has is not known until it answers the next save.
    function stay() {
      leaving = false;
      handedOn = false;
      inFlight = false;
      pending = null;
      dirty = true;
      closeFields(blocked === "handed-over");
      setState("unsaved", text("unconfirmed"));
    }

    form.addEventListener("submit", function (event) {
      if (leaving) {
        stay();
      }
      var button = event.submitter || null;
      if (button && button.value === "merge" && conflictPanel && !conflictPanel.hidden) {
        event.preventDefault();
        merge();
        return;
      }
      // The next page would cut a recording off, so meanwhile this one saves. Only after a
      // hand-over or a refused text it cannot, and the words go before the recording.
      var recording = blocked !== "closed" && blocked !== "handed-over" &&
        Boolean(document.querySelector("[data-scribe-capture]:is([data-phase=recording], " +
          "[data-phase=paused], [data-phase=offline], [data-phase=stopping])"));
      if (recording || inFlight || pending || blocked === "denied" || !navigator.onLine) {
        // The form would meet the revision of the command before it, or lead to a page
        // that has no place for these words. So they go out from here first, and the
        // form follows once the server has them.
        event.preventDefault();
        flush();
        savePressed = inFlight && !recording ? button : null;
        return;
      }
      clearTimers();
      setState("saving", text("saving"));
    });

    // Last on the way up: nobody has stopped it, so the browser takes the form.
    document.addEventListener("submit", function (event) {
      if (event.defaultPrevented || (event.target !== form && event.target !== finalizeForm)) {
        return;
      }
      clearTimers();
      leaving = true;
      handedOn = event.target === form;
      closeFields(true);
      setState("saving", text("saving"));
    });

    // A page that is left gives the editing back, so that the next one can save at once.
    // Also when nobody wrote on it: the page that answers a save has the editing from its
    // start, and only the server knows. It says so twice: WebKit drops the word of a page
    // that begins to leave, Firefox that of a tab that closes. Who stays after all takes it
    // again with the next save.
    function giveBack() {
      if (handedOn) {
        return;
      }
      var goodbye = new FormData();
      ["csrfmiddlewaretoken", "version_id", "editor_session"].forEach(function (name) {
        goodbye.append(name, form.elements[name].value);
      });
      goodbye.append("action", "leave");
      navigator.sendBeacon(form.getAttribute("action"), goodbye);
    }
    window.addEventListener("beforeunload", giveBack);
    window.addEventListener("pagehide", giveBack);

    // A press on a button or a link of this page leaves the focus in the field. On a phone
    // what stands below a field moves when it lets go, and the press would meet nothing.
    // The bars of the shell stay where they are, and step aside while somebody types.
    form.closest(".ehr-page").addEventListener("mousedown", function (event) {
      if (form.contains(document.activeElement) &&
          event.target.closest("button, a[href], summary")) {
        event.preventDefault();
      }
    });

    // Somebody is about to leave the note or to end it. A save button pressed before that
    // is forgotten, and an ending finds out at once whether the server has every word.
    document.addEventListener("clinic:context-switch", function (event) {
      savePressed = null;
      if (event.detail.button && !event.detail.answered) {
        flush();
      }
    });

    window.addEventListener("online", function () {
      if (pending && !inFlight && !leaving) {
        send();
      }
    });

    window.addEventListener("offline", function () {
      if (pending && !leaving) {
        setState("retrying", text("retrying"));
      }
    });

    window.addEventListener("pageshow", function (event) {
      if (event.persisted) {
        stay();
      }
    });

    if (conflictPanel && !conflictPanel.hidden) {
      blocked = "conflict";
      dirty = true;
      wireConflict();
    }

    // Words typed before this script ran are an edit too.
    FIELDS.forEach(function (name) {
      var field = form.elements[name];
      if (field.value !== field.defaultValue) {
        field.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });

    // Now the page knows what is saved and can ask, so it offers the endings. On the way to
    // them the words go out without the pause: mostly there is nothing left to ask.
    if (finalizeForm && window.ClinicPatientContext) {
      ["pointerenter", "focusin"].forEach(function (name) {
        finalizeForm.addEventListener(name, function () {
          if (blocked === null && !pending) {
            flush();
          }
        });
      });
      finalizeForm.setAttribute("data-ready", "true");
    }
  }

  // Firefox puts back the words it kept of a closed, copied or restored tab. It finds the
  // fields by address and id, so they may be another visit's. New pages keep none; this is
  // for tabs kept before that, in every field that now says so. Only this input event
  // names no kind of edit, and only there: WebKit sends dictated words with the same
  // empty kind.
  if (window.CSS && CSS.supports("-moz-orient", "inline")) {
    var GUARDED = "main [autocomplete=\"off\"]:not(form)";
    var written = new WeakMap();
    // Words typed before this script ran: Firefox puts the old ones back only after it.
    document.querySelectorAll(GUARDED).forEach(function (field) {
      if (field.value !== field.defaultValue) {
        written.set(field, field.value);
      }
    });
    document.addEventListener("input", function (event) {
      var field = event.target;
      if (!field.matches(GUARDED)) {
        return;
      }
      if (event.isTrusted && event.inputType === "") {
        field.value = written.has(field) ? written.get(field) : field.defaultValue;
        event.stopImmediatePropagation();
        return;
      }
      written.set(field, field.value);
    }, true);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", enhance);
  } else {
    enhance();
  }
})();
