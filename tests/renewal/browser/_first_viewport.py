"""Where a screen's work starts, whether it fits its window, and what a person sees.

``assert_work_starts`` holds a screen to its budget: the first visit, field,
message or amount, marked ``data-work-start``, is in sight within the first 320
CSS px at a desk and on a phone. ``assert_reflows`` holds the layout at every
supported width and at 200% zoom. Call them from the screen's own suite once
the page has loaded. The page gets its own viewport, zoom and scroll position
back afterwards, also when a check fails. ``assert_seen`` takes the page as it
stands: a person sees every line of these elements.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Final, TypedDict

from renewal.browser._page_wait import evaluate_all_js, evaluate_js

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Locator, Page, ViewportSize

DESK: Final[ViewportSize] = {"width": 1280, "height": 900}
PHONE: Final[ViewportSize] = {"width": 375, "height": 812}
# The last one is how the required suites zoom: the wide layout in half the room.
REFLOW: Final[tuple[tuple[ViewportSize, int], ...]] = (
    ({"width": 320, "height": 640}, 100),
    (PHONE, 100),
    ({"width": 768, "height": 1024}, 100),
    ({"width": 1024, "height": 768}, 100),
    (DESK, 100),
    (DESK, 200),
)


class Marker(TypedDict):
    """One ``[data-work-start]`` element, measured from the top of the page."""

    name: str
    top: float
    unseen: str  # why nobody can see it, empty when it is in sight


class Seen(TypedDict):
    """What a person sees of one element."""

    text: str
    painted: bool
    top: float
    outside: list[list[float]]  # the lines of its words that leave the window
    covered: list[list[float]]  # the corners of its lines with something over them


class NarrowLabel(TypedDict):
    """A label with less room than the longest piece that cannot break."""

    text: str
    width: float
    needs: float


class Fit(TypedDict):
    """The width a page has, the width it takes and what does not fit in it."""

    room: int
    takes: int
    widest: str
    hides: str
    labels: list[NarrowLabel]


# Resolve with the first measurement that two rendering updates in a row agree
# on, once the new width, the fonts and any transition have been applied.
# evaluate_js ends the wait with an error if that never happens.
_SETTLED_HEAD: Final = """(width) => new Promise((resolve) => {
  const root = document.documentElement;
  const name = (element) => element.tagName.toLowerCase()
    + (element.id ? '#' + element.id : '')
    + Array.from(element.classList, (item) => '.' + item).join('');
  const shown = (element) =>
    element.checkVisibility({opacityProperty: true, visibilityProperty: true});
  // The boxes around an element that can cut it. An absolute one is held by the
  // box that places it, not by its parent; body and html are the page itself.
  const holders = (element) => {
    const found = [];
    for (let at = element; at;) {
      const placed = ['absolute', 'fixed'].includes(getComputedStyle(at).position);
      at = placed ? at.offsetParent : at.parentElement;
      if (!at || at === document.body || at === root) break;
      found.push(at);
    }
    return found;
  };
  // Measure under extra rules. They come and go within one step, so the page
  // is never painted with them.
  const under = (rules, measureNow) => {
    const own = [...document.adoptedStyleSheets];
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(rules);
    document.adoptedStyleSheets = [...own, sheet];
    try {
      return measureNow();
    } finally {
      document.adoptedStyleSheets = own;
    }
  };
  const measure = """
_SETTLED_TAIL: Final = """;
  let previous = null;
  const look = () => {
    // A phone context widens innerWidth, not clientWidth, when a page overflows.
    const ready = [innerWidth, root.clientWidth].includes(width)
      && document.readyState === 'complete' && document.fonts.status === 'loaded'
      && !document.getAnimations().some((item) => item.playState === 'running');
    const measured = ready ? measure() : null;
    const signature = JSON.stringify(measured);
    if (ready && signature === previous) {
      resolve(measured);
      return;
    }
    previous = signature;
    requestAnimationFrame(look);
  };
  requestAnimationFrame(look);
})"""

_MARKERS_JS: Final = (
    _SETTLED_HEAD
    + """() => {
    const control = 'input:not([type="hidden"]), select, textarea, button, img, svg,'
      + ' canvas, video';
    const holdsWork = (element) => {
      if (element.matches(control)
        || Array.from(element.querySelectorAll(control)).some(shown)) return true;
      const texts = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      while (texts.nextNode()) {
        const parent = texts.currentNode.parentElement;
        if (texts.currentNode.data.trim() && shown(parent)
          && !parent.closest('.visually-hidden')) return true;
      }
      return false;
    };
    const covers = (element) => {
      const {backgroundColor, backgroundImage} = getComputedStyle(element);
      return shown(element) && (backgroundColor !== 'rgba(0, 0, 0, 0)'
        || backgroundImage !== 'none' || element.matches('img, video, canvas, iframe'));
    };
    // What the window and the boxes around an element leave of its own box.
    const partInSight = (element) => {
      let {left, top, right, bottom} = element.getBoundingClientRect();
      left = Math.max(left, 0);
      top = Math.max(top, 0);
      right = Math.min(right, root.clientWidth);
      for (const box of holders(element)) {
        const {overflowX, overflowY} = getComputedStyle(box);
        const edge = box.getBoundingClientRect();
        if (overflowX !== 'visible') {
          left = Math.max(left, edge.left);
          right = Math.min(right, edge.right);
        }
        if (overflowY !== 'visible') {
          top = Math.max(top, edge.top);
          bottom = Math.min(bottom, edge.bottom);
        }
      }
      return {left, top, right, bottom};
    };
    const unseen = (element, part) => {
      if (!shown(element) || getComputedStyle(element).contentVisibility === 'hidden') {
        return 'is hidden';
      }
      // At least a line of text is in sight, or all of something smaller.
      const own = element.getBoundingClientRect();
      if (Math.min(own.width, own.height) <= 1
        || part.right - part.left < Math.min(own.width, 16)
        || part.bottom - part.top < Math.min(own.height, 16)) return 'is cut off';
      if (!holdsWork(element)) return 'is empty';
      // Look at its first line, where the work starts and halfway along.
      const line = element.getClientRects()[0];
      const left = Math.max(line.left, part.left);
      const right = Math.min(line.right, part.right);
      const top = Math.max(line.top, part.top);
      const y = top + Math.min((Math.min(line.bottom, part.bottom) - top) / 2, 24);
      for (const x of [left + Math.min((right - left) / 2, 8), (left + right) / 2]) {
        const first = document.elementsFromPoint(x, y).find((item) =>
          item.contains(element) || element.contains(item) || covers(item));
        if (first && !element.contains(first)) {
          return first.contains(element) ? 'is not drawn' : 'is behind ' + name(first);
        }
      }
      return '';
    };
    return under('* { pointer-events: auto !important }', () =>
      Array.from(document.querySelectorAll('[data-work-start]'), (element) => {
        const part = partInSight(element);
        return {name: name(element), top: part.top, unseen: unseen(element, part)};
      }));
  }"""
    + _SETTLED_TAIL
)

_FIT_JS: Final = (
    _SETTLED_HEAD
    + """() => {
    const all = Array.from(document.querySelectorAll('label, legend')).filter(
      (label) => shown(label) && label.getBoundingClientRect().width > 1);
    const widthsOf = () => all.map((label) => label.getBoundingClientRect().width);
    const widths = widthsOf();
    // The browser itself knows what cannot break: words, whatever the markup
    // inside them, no-break spaces and text that does not wrap. A float takes
    // its own width; WebKit does not size an absolute legend.
    const needs = under(`label, legend { float: left !important; flex: none !important;
        width: min-content !important; min-width: 0 !important;
        max-width: none !important; transition: none !important }
      label, legend, label *, legend * { overflow-wrap: normal !important;
        word-break: normal !important }`, widthsOf);
    const labels = all.map((label, index) => ({
      text: label.textContent.trim().replace(/\\s+/g, ' '),
      width: widths[index], needs: needs[index],
    })).filter((label) => label.needs > label.width + 1);

    const fit = {room: root.clientWidth, takes: root.scrollWidth, widest: '',
      hides: '', labels};
    // Hiding what is too wide stops the scroll, not the problem. A field scrolls
    // its own text, and an ellipsis says that there is more.
    const cut = [document.body, ...document.body.querySelectorAll('*')].find((box) => {
      if (box.scrollWidth <= box.clientWidth + 1 || box.clientWidth <= 1) return false;
      const {overflowX, textOverflow} = getComputedStyle(box);
      return ['hidden', 'clip'].includes(overflowX) && textOverflow !== 'ellipsis'
        && !box.matches('input, select, textarea') && shown(box);
    });
    if (cut) {
      fit.hides = `${name(cut)} hides content, ${cut.scrollWidth}px wide in`
        + ` ${cut.clientWidth}px`;
    }
    if (fit.takes > fit.room) {
      // A region that scrolls keeps what it holds.
      const inPage = (element) => holders(element).every(
        (box) => getComputedStyle(box).overflowX === 'visible');
      let right = 0;
      for (const element of document.body.querySelectorAll('*')) {
        const edge = element.getBoundingClientRect().right;
        if (edge > right && shown(element) && inPage(element)) {
          right = edge;
          fit.widest = name(element);
        }
      }
    }
    return fit;
  }"""
    + _SETTLED_TAIL
)
# Reads and changes nothing. An opacity of 0 takes clicks but shows nothing, so the
# element around each visible piece of text has to be painted. With ``only`` it looks at
# these words; an element without words counts as its box.
_SEEN_JS: Final = """(elements, only) => elements.map((element) => {
  const painted = (item) =>
    item.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const texts = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const pieces = [];
  while (texts.nextNode()) {
    const {currentNode} = texts;
    const at = only ? currentNode.data.indexOf(only) : 0;
    if (at < 0 || !currentNode.data.trim()) continue;
    const words = document.createRange();
    words.setStart(currentNode, at);
    words.setEnd(currentNode, only ? at + only.length : currentNode.data.length);
    const lines = Array.from(words.getClientRects()).filter(({width}) => width > 1);
    if (lines.length) pieces.push({holder: currentNode.parentElement, lines});
  }
  const box = element.getBoundingClientRect();
  if (!element.textContent.trim() && box.width > 1) {
    pieces.push({holder: element, lines: [box]});
  }
  const lines = pieces.flatMap((piece) => piece.lines);
  const corners = lines.flatMap(({left, top, right, bottom, width, height}) =>
    element.textContent.trim()
      ? [left + 1, right - 1].flatMap(
        (x) => [0.15, 0.85].map((part) => [x, top + height * part]))
      : [[left + 1, top + height / 2], [right - 1, top + height / 2],
        [left + width / 2, top + 1], [left + width / 2, bottom - 1]]);
  const over = ([x, y]) => !element.contains(document.elementFromPoint(x, y));
  return {
    text: element.textContent.trim().replace(/\\s+/g, ' '),
    painted: pieces.length > 0 && painted(element)
      && pieces.every(({holder}) => painted(holder)),
    top: Math.min(...lines.map(({top}) => top)),
    outside: lines.filter(({left, top, right, bottom}) => left < -0.5 || top < -0.5
      || right > innerWidth + 0.5 || bottom > innerHeight + 0.5)
      .map(({left, top, right, bottom}) => [left, top, right, bottom]),
    covered: corners.filter(over),
  };
})"""
_OWN_VIEW_JS: Final = "() => [document.documentElement.style.zoom, scrollX, scrollY]"
_VIEW_JS: Final = """([zoom, left, top]) => {
  document.documentElement.style.zoom = zoom;
  scrollTo({left, top, behavior: 'instant'});
}"""


@contextmanager
def _own_view(page: Page) -> Iterator[None]:
    """Give the page its viewport, zoom and scroll position back at the end."""
    size = page.viewport_size
    view = evaluate_js(page, _OWN_VIEW_JS)
    try:
        yield
    finally:
        if size is not None:
            page.set_viewport_size(size)
        evaluate_js(page, _VIEW_JS, view)


def _show(page: Page, size: ViewportSize, zoom: int = 100) -> str:
    """Show the top of the page at one size and zoom, and name them."""
    page.set_viewport_size(size)
    evaluate_js(page, _VIEW_JS, ["" if zoom == 100 else str(zoom / 100), 0, 0])
    label = f"{size['width']}x{size['height']}"
    return label if zoom == 100 else f"{label} at {zoom}% zoom"


def assert_work_starts(page: Page, budget: int = 320) -> None:
    """The one ``[data-work-start]`` in sight starts at most ``budget`` px down."""
    with _own_view(page):
        for size in (DESK, PHONE):
            label = _show(page, size)
            markers: list[Marker] = evaluate_js(page, _MARKERS_JS, size["width"])
            seen = [marker for marker in markers if not marker["unseen"]]
            found = ", ".join(
                f"{m['name']} {m['unseen'] or 'at {:g}px'.format(m['top'])}"
                for m in markers
            )
            assert len(seen) == 1, (
                f"{label}: expected one visible [data-work-start], found {len(seen)}"
                f" of {len(markers)} in the page{': ' + found if found else ''}"
            )
            assert seen[0]["top"] <= budget, (
                f"{label}: the work starts {seen[0]['top']:g}px down, over the"
                f" budget of {budget}px ({seen[0]['name']})"
            )


def assert_reflows(page: Page) -> None:
    """No sideways scroll, nothing cut off and no label narrower than a word."""
    with _own_view(page):
        for size, zoom in REFLOW:
            label = _show(page, size, zoom)
            fit: Fit = evaluate_js(page, _FIT_JS, size["width"])
            assert fit["takes"] <= fit["room"], (
                f"{label}: the page scrolls sideways, {fit['takes']}px of content in"
                f" {fit['room']}px; {fit['widest']} reaches furthest"
            )
            assert not fit["hides"], f"{label}: {fit['hides']}"
            narrow = "; ".join(
                f"{item['text']!r} has {item['width']:.0f}px and needs"
                f" {item['needs']:.0f}px"
                for item in fit["labels"]
            )
            assert not narrow, (
                f"{label}: a label is narrower than its longest word: {narrow}"
            )


def read_seen(parts: Locator, only: str | None = None) -> list[Seen]:
    """What a person sees of each part, or of these words in it, without judging."""
    seen: list[Seen] = evaluate_all_js(parts, _SEEN_JS, only)
    return seen


def assert_seen(parts: Locator, only: str | None = None) -> list[str]:
    """Each part is painted, whole, inside the window and under nothing else.

    With ``only``, these words of it are; the rest may give way. Return the words of
    the parts, so that the caller can say which ones it expects.
    """
    seen = read_seen(parts, only)
    assert seen, "nothing to see"
    for part in seen:
        assert part["painted"], f"not painted: {part}"
        assert not part["outside"], f"past the window: {part}"
        assert not part["covered"], f"covered or cut: {part}"
    return [part["text"] for part in seen]
