(function () {
  "use strict";

  var TYPING = "input, select, textarea, [contenteditable]";

  function boardOf(root) {
    return root.querySelector("#inbox-board, #today-board");
  }

  function items(root) {
    return Array.prototype.slice.call(root.querySelectorAll("[data-worklist-item]"));
  }

  function focusAnswer(board) {
    var answer = board.querySelector("[data-focus-error], [autofocus]");
    if (answer) answer.focus();
  }

  function enhance() {
    var root = document.querySelector("[data-worklist]");
    if (!root || root.dataset.worklistEnhanced) return;
    root.dataset.worklistEnhanced = "true";
    var pending = null;
    var again = false;
    var stopped = false;
    var stale = root.querySelector("[data-worklist-stale]");
    var saving = root.querySelector("[data-worklist-saving]");
    var offline = root.querySelector("[data-worklist-offline]");
    var pollWarning = false;

    function networkState() {
      setLiveNotice(offline, navigator.onLine === false);
    }

    function editing(board) {
      return board.querySelector(
        "form[data-worklist-dirty], details[open], [data-bulk-preview], " +
        "input[data-worklist-select]:checked"
      ) || (board.contains(document.activeElement) &&
        document.activeElement.closest("form"));
    }

    function markDirty(event) {
      var form = event.target instanceof Element && event.target.closest("form");
      if (form && !form.hasAttribute("data-worklist-refresh")) {
        form.setAttribute("data-worklist-dirty", "true");
      }
    }

    function refreshable(board) {
      return Boolean(board.querySelector("form[data-worklist-refresh]"));
    }

    function body(board) {
      return new URLSearchParams(
        new FormData(board.querySelector("form[data-worklist-refresh]"))
      ).toString();
    }

    function stampOf(board) {
      return board.querySelector("[data-refreshed-at]");
    }

    function comparable(board) {
      var copy = board.cloneNode(true);
      stampOf(copy).textContent = "";
      items(copy).forEach(function (item) { item.removeAttribute("aria-current"); });
      copy.querySelectorAll("[autofocus]").forEach(function (part) {
        part.removeAttribute("autofocus");
      });
      copy.querySelectorAll("input[name=csrfmiddlewaretoken]").forEach(function (input) {
        input.removeAttribute("value");
      });
      return copy;
    }

    // What the board tells, without what the reader has opened or filled in.
    function told(board) {
      return Array.prototype.map.call(
        board.querySelectorAll("[data-worklist-item], [data-inbox-count]"),
        function (part) { return part.id + part.textContent; }
      ).join(" ").replace(/\s+/g, " ");
    }

    // The counts are no form: they stay true while the reader holds the list. More
    // critical items are said once: here, or by the notice that appears with them.
    function sayCritical(current, next) {
      var critical = function (board) {
        var row = board.querySelector(".worklist-alerts [data-inbox-count=critical]");
        var number = row ? row.querySelector("dd").textContent : "0";
        return { number: parseInt(number, 10), text: row ?
          row.querySelector("dt").textContent.trim() + " " + number : "" };
      };
      if (critical(next).number > critical(current).number && window.ClinicAnnouncer) {
        window.ClinicAnnouncer.announce(root.querySelector("h1").textContent + ": " +
          critical(next).text, { toast: false });
      }
    }

    // The notice takes room above the list, so the line in hand is held here too,
    // also at the top of the page. It moves only when what is pinned would cover it.
    function holdList(current, next) {
      var counts = current.querySelector(".worklist-alerts");
      var line = lineIn(current);
      var top = line && line.getBoundingClientRect().top;
      if (stale && stale.hidden && told(current) !== told(next)) stale.hidden = false;
      else sayCritical(current, next);
      if (counts) keepPlace(counts, next.querySelector(".worklist-alerts"));
      pin();
      holdLine(line, top);
      var pins = current.querySelector(".worklist-summary") ||
        (stale && !stale.hidden && stale);
      if (pins && line && line === document.activeElement &&
          line.getBoundingClientRect().top < pins.getBoundingClientRect().bottom) {
        line.scrollIntoView({ block: "nearest", behavior: "instant" });
      }
    }

    // The pinned counts stand under whatever else is pinned to the top.
    function pin() {
      if (deferLiveRefresh(pin)) return;
      var banner = document.querySelector(".patient-banner");
      var style = document.documentElement.style;
      var pinned = banner && getComputedStyle(banner).position === "sticky";
      style.setProperty("--worklist-top", (pinned ? banner.offsetHeight : 0) + "px");
      style.setProperty("--worklist-notice", (stale ? stale.offsetHeight : 0) + "px");
    }

    function inSight(part) {
      var box = part.getBoundingClientRect();
      return box.bottom > 0 && box.top < window.innerHeight;
    }

    // The control in use, or else the first row in the window.
    function lineIn(board) {
      var active = board.contains(document.activeElement) && document.activeElement;
      return active && active.id && inSight(active) ? active :
        items(board).filter(inSight)[0];
    }

    function holdLine(line, top) {
      if (line) window.scrollBy({
        top: line.getBoundingClientRect().top - top, behavior: "instant"
      });
    }

    // What the reader has in hand, by id: the focus, the selected row, what was
    // scrolled, and the line they look at, also when a row above it goes away. At
    // the top of the page new work shows itself instead.
    function keepPlace(current, next) {
      var active = current.contains(document.activeElement) && document.activeElement;
      var row = active && active.closest("[data-worklist-item]");
      var selected = current.querySelector("[data-worklist-item][aria-current]");
      var scrolled = Array.prototype.filter.call(
        current.querySelectorAll("[id]"),
        function (part) { return part.scrollLeft || part.scrollTop; }
      ).map(function (part) { return [part.id, part.scrollLeft, part.scrollTop]; });
      var line = window.scrollY > 0 && lineIn(current);
      var top = line && line.getBoundingClientRect().top;
      current.replaceWith(next);
      selected = selected && document.getElementById(selected.id);
      if (selected) selected.setAttribute("aria-current", "true");
      scrolled.forEach(function (place) {
        var part = document.getElementById(place[0]);
        if (part) part.scrollTo(place[1], place[2]);
      });
      var kept = active && (document.getElementById(active.id) ||
        (row && document.getElementById(row.id)));
      if (kept) kept.focus({ preventScroll: true });
      holdLine(line && document.getElementById(line.id), top);
    }

    function refresh() {
      var board = boardOf(root);
      if (!board || stopped || deferLiveRefresh(refresh)) return;
      if (pending) {
        again = true;
        return;
      }
      var csrf = root.querySelector("[name=csrfmiddlewaretoken]");
      if (!csrf) return;
      pending = new AbortController();
      fetch(window.location.pathname, refreshable(board) ? {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "HX-Request": "true",
          "X-CSRFToken": csrf.value,
          "Content-Type": "application/x-www-form-urlencoded"
        },
        body: body(board),
        signal: pending.signal
      } : {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "HX-Request": "true" },
        signal: pending.signal
      }).then(function (response) {
        if (response.status === 403 || response.status === 404) {
          stopped = true;
          window.location.reload();
          return null;
        }
        if (!response.ok) throw new Error("worklist unavailable");
        return response.text();
      }).then(function (text) {
        var current = boardOf(root);
        var page, next;
        if (text === null || stopped || !current) return;
        if (current !== board) {
          // A command answered first; what was asked before it is out of date.
          again = true;
          return;
        }
        if (deferLiveRefresh(refresh)) {
          // The release owns the catch-up, including any hints queued in flight.
          again = false;
          return;
        }
        page = new DOMParser().parseFromString(text, "text/html");
        next = page.getElementById(current.id);
        if (!next) throw new Error("worklist unavailable");
        if (editing(current)) {
          holdList(current, next);
          if (pollWarning) networkState();
          pollWarning = false;
          return;
        }
        if (comparable(current).isEqualNode(comparable(next))) {
          // Keep the board, and the reader's focus in it, when only the minute moved.
          stampOf(current).textContent = stampOf(next).textContent;
        } else {
          sayCritical(current, next);
          keepPlace(current, next);
          if (window.htmx) window.htmx.process(next);
        }
        if (stale) stale.hidden = true;
        // A successful read does not confirm a failed form submission.
        if (pollWarning) networkState();
        pollWarning = false;
      }).catch(function (error) {
        if (error.name !== "AbortError" && offline && offline.hidden) {
          pollWarning = true;
          setLiveNotice(offline, true);
        }
      }).finally(function () {
        pending = null;
        if (again && !stopped) {
          again = false;
          refresh();
        }
      });
    }

    function move(step) {
      var list = items(root);
      if (!list.length) return;
      var index = list.indexOf(document.activeElement &&
        document.activeElement.closest &&
        document.activeElement.closest("[data-worklist-item]"));
      var target = list[Math.max(0, Math.min(list.length - 1, index + step))];
      if (index < 0) target = list[step > 0 ? 0 : list.length - 1];
      list.forEach(function (item) { item.removeAttribute("aria-current"); });
      target.setAttribute("aria-current", "true");
      target.focus();
    }

    document.addEventListener("keydown", function (event) {
      var key, item, primary, select;
      if (event.altKey || event.ctrlKey || event.metaKey || event.defaultPrevented) return;
      if (event.target instanceof Element && event.target.closest(TYPING)) return;
      key = event.key.toLowerCase();
      item = event.target instanceof Element &&
        event.target.matches("[data-worklist-item]") ? event.target : null;
      primary = item && item.querySelector("[data-worklist-primary]:not([disabled])");
      select = item && item.querySelector("input[data-worklist-select]");
      if (key === "j" || key === "k") {
        event.preventDefault();
        move(key === "j" ? 1 : -1);
      } else if (key === "enter" && primary) {
        event.preventDefault();
        primary.click();
      } else if (key === "x" && select) {
        event.preventDefault();
        select.checked = !select.checked;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });

    root.addEventListener("input", markDirty);
    root.addEventListener("change", markDirty);

    document.addEventListener("htmx:beforeRequest", function (event) {
      if (!root.contains(event.detail.elt)) return;
      root.setAttribute("aria-busy", "true");
      if (saving) saving.hidden = false;
      if (offline) offline.hidden = true;
    });
    document.addEventListener("htmx:beforeSwap", function (event) {
      if (!root.contains(event.detail.elt)) return;
      var status = event.detail.xhr.status;
      if (status === 400 || status === 409) {
        event.detail.shouldSwap = true;
        event.detail.isError = false;
      } else if (status === 403 || status === 404) {
        stopped = true;
        window.location.reload();
      }
    });
    document.addEventListener("htmx:afterRequest", function () {
      root.removeAttribute("aria-busy");
      if (saving) saving.hidden = true;
    });
    document.addEventListener("htmx:afterSwap", function () {
      var board = boardOf(root);
      if (board) focusAnswer(board);
      if (stale) stale.hidden = true;
    });
    document.addEventListener("htmx:sendError", function () {
      pollWarning = false;
      root.removeAttribute("aria-busy");
      if (saving) saving.hidden = true;
      if (offline) {
        offline.hidden = false;
        offline.focus();
      }
    });

    window.addEventListener("offline", networkState);
    window.addEventListener("online", networkState);
    networkState();
    var pins = new ResizeObserver(pin);
    [document.querySelector(".patient-banner"), stale].forEach(function (part) {
      if (part) pins.observe(part);
    });
    document.body.addEventListener("rt:inbox", refresh);
    document.body.addEventListener("rt:poll", refresh);
    window.addEventListener("pagehide", function () {
      stopped = true;
      if (pending) pending.abort();
    });
    window.addEventListener("pageshow", function (event) {
      if (event.persisted) {
        stopped = false;
        refresh();
      }
    });
    var board = boardOf(root);
    if (board) focusAnswer(board);
  }

  document.addEventListener("DOMContentLoaded", enhance);
}());
