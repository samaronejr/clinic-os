/* Patient-context switch guard for forms marked data-context-switch (the
   command palette's patient rows, the banner's "Close patient", the palette
   page). Before such a form leaves, the page is asked whether it holds work
   bound to the current patient:
   - a cancelable "clinic:context-switch" event on document (todo 40 capture
     binding calls preventDefault to hold it). It names the form, the button of
     an ending, and whether the question about the note is answered already;
   - unsaved editor state (#save-state of the encounter, [data-editor]).
   If anything holds it, the #context-switch-dialog (rendered with the
   banner) asks keep or discard; without that dialog a held switch simply
   does not happen.
   Keep changes nothing; discard submits the original form with
   unsaved=discard. Nothing is stored and nothing is retargeted: the server
   runs its own switch guards again.
   Links, the browser's buttons, a reload and closing the tab are not forms:
   while the consultation's note or a prescription has text that the server has
   not saved, the browser asks before them. What saves the text, and what was
   answered here, goes on without a second question. Somebody who writes on in
   the note while a link or a tool is loading stays on the page.
   Finalizing and discarding take the saved version, so they leave only when
   the server has every word. Until then the same dialog, named after the
   pressed button, shows the note's own line, and its button waits for that
   line. Where these words cannot be saved from here (another tab has the
   draft, or the server refused them), it asks whether to end without them.
   No ending is kept for later: each one leaves by a press, or not at all.
   Closing the visit is an ending too. Without a note that somebody finalized the
   dialog asks first, in the form's own words (data-question).
   One press is one press, also when it is a double click, a double tap or a key held
   down. */
(function () {
  "use strict";

  if (window.ClinicPatientContext) {
    return;
  }

  var asked = null;        // the form the dialog is about, with its button if it ends the note
  var replaced = [];       // the dialog's own words, while it is about an ending
  var sending = false;     // an ending that was let through, on its way past the listener below
  var intended = false;    // the next departure needs no question
  var loading = false;     // another page is on its way, and nothing had to be asked any more
  var NOTE = "#soap-form[data-autosave]";
  var UNSAVED = "#save-state[data-state=\"unsaved\"], #save-state[data-state=\"saving\"], "
    + "#save-state[data-state=\"retrying\"], #save-state[data-state=\"conflict\"], "
    + "#save-state[data-state=\"locked-by-other\"], #save-state[data-state=\"error\"], "
    + "[data-editor][data-save-state=\"unsaved\"], [data-editor][data-save-state=\"saving\"], "
    + "[data-editor][data-save-state=\"error\"], [data-editor][data-save-state=\"offline\"], "
    + "[data-editor][data-save-state=\"conflict\"]";

  // A changed prescription, which has no saving of its own: its page marks the line.
  var PRESCRIPTION = "#save-state[data-state=\"unsaved\"] ~ #prescription-form";

  // What the note's line says. Until the script that keeps it has started, the line is
  // still the server's, and the fields tell whether somebody typed.
  function noteState() {
    var form = document.querySelector(NOTE);
    if (!form) {
      return "saved";
    }
    var typed = !form.hasAttribute("data-enhanced") &&
      Array.prototype.some.call(form.querySelectorAll("textarea"), function (field) {
        return field.value !== field.defaultValue;
      });
    return typed ? "unsaved" : form.querySelector("#save-state").getAttribute("data-state");
  }

  function held(form, button, answered) {
    var event = new CustomEvent("clinic:context-switch", {
      bubbles: true,
      cancelable: true,
      detail: { form: form, button: button, answered: answered, handled: false }
    });
    var allowed = document.dispatchEvent(event);
    return {
      blocked: !allowed || noteState() !== "saved" || Boolean(document.querySelector(UNSAVED)),
      handled: event.detail.handled
    };
  }

  function dialog() {
    return document.getElementById("context-switch-dialog");
  }

  function say(node, words) {
    replaced.push({ node: node, words: node.textContent });
    node.textContent = words;
  }

  function forget() {
    asked = null;
    watcher.disconnect();
    replaced.forEach(function (entry) { entry.node.textContent = entry.words; });
    replaced = [];
    var body = dialog().querySelector(".dialog-body");
    body.removeAttribute("aria-live");
    body.style.minHeight = "";
    dialog().querySelector("[data-context-discard]").disabled = false;
  }

  // What the dialog says about an ending and allows, again at every change of the note's line.
  function tell() {
    var state = noteState();
    var refused = state === "locked-by-other" || state === "error";
    var words = document.getElementById("save-state").textContent;
    if (refused) {
      words = asked.form.getAttribute("data-text-lost");
      if (asked.button.value === "finalize") {
        words = document.querySelector(".ehr-held").textContent.trim() + " " + words;
      }
    }
    // A shorter line must not bring this button to where the way back has just stood.
    var body = dialog().querySelector(".dialog-body");
    body.style.minHeight = body.offsetHeight + "px";
    body.textContent = words;
    dialog().querySelector("[data-context-discard]").disabled = !refused && state !== "saved";
  }

  var watcher = new MutationObserver(tell);

  function ask(form, button) {
    var confirm = dialog();
    if (!confirm || typeof confirm.showModal !== "function") {
      return; /* Without the dialog nothing is dropped silently. */
    }
    forget();
    asked = { form: form, button: button };
    if (button) {
      var name = button.textContent.trim();
      var body = confirm.querySelector(".dialog-body");
      say(confirm.querySelector(".dialog-title"), name + "?");
      say(confirm.querySelector("[data-context-discard]"), name);
      say(confirm.querySelector("[data-context-keep]"), form.getAttribute("data-text-back"));
      say(body, form.getAttribute("data-question") || "");
      if (!form.hasAttribute("data-question")) {
        body.setAttribute("aria-live", "polite");
        tell();
        watcher.observe(document.getElementById("save-state"), {
          attributes: true, attributeFilter: ["data-state"]
        });
      }
    }
    confirm.showModal();
    var keep = confirm.querySelector("[data-context-keep]");
    if (keep) {
      keep.focus();
    }
  }

  function leave(form, button, unsaved) {
    // What the server asks itself where no script has asked.
    var answer = unsaved && form.querySelector("[data-answer]");
    if (answer) {
      answer.disabled = false;
    }
    if (button) {
      sending = true;
      form.requestSubmit(button);
      sending = false;
      return;
    }
    var marker = form.querySelector("input[name=unsaved]");
    if (marker) {
      marker.value = unsaved ? "discard" : "";
    }
    intended = true;
    form.submit();
  }

  // The one door for a tool and for an ending (then with its button): may it leave as the
  // note stands now? If not, somebody is asked, or nobody can tell yet what would be lost.
  function mayLeave(form, button) {
    if (form.matches("#finalize-form") && !form.hasAttribute("data-ready")) {
      return false;
    }
    var decision = held(form, button, false);
    var blocked = decision.blocked || form.hasAttribute("data-question");
    if (!decision.handled && blocked) {
      ask(form, button);
    }
    return !decision.handled && !blocked;
  }

  // A feature with richer choices owns an attempt that it handled. Its continuation comes
  // back here after its bound work is resolved, preserving every guard.
  function request(form, button) {
    if (mayLeave(form, button)) {
      leave(form, button, false);
    }
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    var ending = form.matches("#close-form") || (form.matches("#finalize-form") && document.querySelector(NOTE))
      ? event.submitter : null;
    if (ending && !sending && !mayLeave(form, ending)) {
      event.preventDefault();
    } else if (form.matches("form[data-context-switch]")) {
      event.preventDefault();
      request(form);
    }
  }, true);

  // Last on the way up: a save that has to go out from the page first has cancelled the event.
  document.addEventListener("submit", function (event) {
    if (!event.defaultPrevented && event.target.matches("#soap-form, #finalize-form, #prescription-form")) {
      intended = true;
    }
  });

  window.addEventListener("beforeunload", function (event) {
    loading = intended || (noteState() === "saved" && !document.querySelector(PRESCRIPTION));
    intended = false;
    if (!loading) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  // Somebody who writes on stays: the next page would take these words along.
  document.addEventListener("input", function (event) {
    if (loading && event.target.closest(NOTE)) {
      loading = false;
      window.stop();
    }
  }, true);

  // The second click of a double click, the second tap of a double tap and the repeats of a
  // held key belong to the press before them. Once that has opened or closed a question,
  // this one or the recorder's, they press nothing: they would meet an answer nobody has
  // read, or what is behind it. A save and an ending go out once in any case.
  var QUESTIONS = "#context-switch-dialog, [data-capture-dialog]";
  var ONCE = NOTE + " button, " + NOTE + " ~ .ehr-finish button";
  var began = { click: null, key: null };   // the question in which the last press began

  function onePress(event, kind, again) {
    var question = event.target.closest(QUESTIONS);
    if (!again) {
      began[kind] = question;
    } else if (question !== began[kind] || event.target.closest(ONCE)) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }

  // The browser counts the clicks of a mouse. A tap of a finger or a pen it may always take
  // for a first click, as Safari does, so there the time and the place tell.
  var tapped = false;
  var last = { at: -Infinity, x: 0, y: 0 };

  window.addEventListener("pointerup", function (event) {
    tapped = event.pointerType !== "mouse";
  }, true);

  // On the window, before the recorder's own listener for links.
  window.addEventListener("click", function (event) {
    var again = event.detail > 1 || (tapped && event.detail === 1 &&
      event.timeStamp - last.at < 500 &&
      Math.hypot(event.clientX - last.x, event.clientY - last.y) < 24);
    if (event.detail) {
      last = { at: event.timeStamp, x: event.clientX, y: event.clientY };
    }
    onePress(event, "click", again);
  }, true);

  // Enter presses at every repeat. Space presses when it is let go, but where it has
  // repeated last.
  window.addEventListener("keydown", function (event) {
    if (event.key === "Enter" || event.key === " ") {
      onePress(event, "key", event.repeat);
    }
  }, true);

  document.addEventListener("click", function (event) {
    var confirm = dialog();
    if (!confirm || !confirm.contains(event.target)) {
      return;
    }
    if (event.target.closest("[data-context-keep]")) {
      confirm.close();
    } else if (event.target.closest("[data-context-discard]")) {
      var answered = asked;
      confirm.close();
      forget();
      // The note's question is answered, but a recording may have started behind it.
      if (answered && !held(answered.form, answered.button, true).handled) {
        leave(answered.form, answered.button, true);
      }
    }
  });

  document.addEventListener("close", function (event) {
    if (event.target === dialog() && !event.target.open) {
      forget();
    }
  }, true);

  window.ClinicPatientContext = { request: request };
})();
