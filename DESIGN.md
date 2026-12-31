---
name: Clinic OS
description: Cool, neutral clinical workspace carrying the Clinic Ops navy and teal identity, with a navy dark theme and a compact density.
colors:
  brand-cyan: "#00e5d0"
  brand-teal: "#00b894"
  brand-teal-deep: "#007a87"
  brand-navy: "#0f2d3a"
  paper: "#f1f5f7"
  paper-raised: "#ffffff"
  paper-sunken: "#e7edf0"
  paper-line: "#d3dde2"
  ink: "#0f2d3a"
  ink-soft: "#4a616c"
  ink-on-dark: "#f2f7f8"
  ink-on-dark-soft: "#b7cbd2"
  ink-on-dark-muted: "#7f98a1"
  nav-hover: "#1b3f4d"
  control-border: "#667c87"
  primary: "#007a87"
  primary-strong: "#005f6b"
  on-primary: "#ffffff"
  selection: "#dcf0f2"
  marker: "#00e5d0"
  focus: "#0f2d3a"
  focus-on-dark: "#00e5d0"
  success: "#2b6443"
  success-tint: "#e2f2e8"
  success-marker: "#00b894"
  error: "#a3271b"
  error-tint: "#fde8e5"
  warning: "#7a4b00"
  warning-tint: "#ffefcc"
  info: "#1d5a8a"
  info-tint: "#e4eff8"
  on-marker: "#0f2d3a"
  scrim: "rgb(15 45 58 / 0.55)"
  viz-1: "#007a87"
  viz-2: "#b36b00"
  viz-3: "#312a86"
  viz-4: "#c4337f"
  viz-5: "#3f6317"
  viz-6: "#69442f"
  dark-canvas: "#0c181e"
  dark-raised: "#14242c"
  dark-sunken: "#1d313a"
  dark-nav: "#081217"
  dark-nav-hover: "#172a33"
  dark-line: "#2b424d"
  dark-ink: "#e7eff2"
  dark-ink-soft: "#a6b9c2"
  dark-control-border: "#8099a4"
  dark-primary: "#5cc8d3"
  dark-primary-strong: "#8adbe2"
  dark-on-primary: "#06222a"
  dark-selection: "#17424c"
  dark-focus: "#00e5d0"
  dark-success: "#92d6ac"
  dark-success-tint: "#143726"
  dark-error: "#f5a99f"
  dark-error-tint: "#43201b"
  dark-warning: "#f2c879"
  dark-warning-tint: "#3a2c0e"
  dark-info: "#a9cdea"
  dark-info-tint: "#16303f"
  dark-scrim: "rgb(2 10 14 / 0.72)"
  dark-viz-1: "#5cc8d3"
  dark-viz-2: "#e0913f"
  dark-viz-3: "#9a87f5"
  dark-viz-4: "#ef6f8e"
  dark-viz-5: "#d8e062"
  dark-viz-6: "#b9e8b0"
typography:
  display:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "2rem"
    fontWeight: 600
    lineHeight: 1.2
  title:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 600
    lineHeight: 1.2
    letterSpacing: "-0.01em"
  heading:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "1.125rem"
    fontWeight: 600
    lineHeight: 1.3
  lede:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "1rem"
    fontWeight: 400
    lineHeight: 1.5
  body:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "1rem"
    fontWeight: 400
    lineHeight: 1.5
  body-rail:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.5
  small:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.5
  label:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 600
    lineHeight: 1.4
  meta:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 400
    lineHeight: 1.5
  micro:
    fontFamily: "IBM Plex Sans, Segoe UI Variable Text, Segoe UI, system-ui, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 400
    fontFeature: "tnum"
rounded:
  control: "0.375rem"
  surface: "0.5rem"
  pill: "999rem"
shadows:
  overlay: "0 1px 2px rgb(15 45 58 / 0.08), 0 8px 24px rgb(15 45 58 / 0.12)"
  dark-overlay: "0 1px 2px rgb(0 0 0 / 0.4), 0 8px 24px rgb(0 0 0 / 0.45)"
spacing:
  "1": "0.25rem"
  "2": "0.5rem"
  "3": "0.75rem"
  "4": "1rem"
  "5": "1.5rem"
  "6": "2rem"
  "7": "2.5rem"
  "8": "3rem"
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.on-primary}"
    typography: "{typography.body}"
    rounded: "{rounded.control}"
    padding: "0.5rem 1rem"
    height: "2.75rem"
  button-primary-hover:
    backgroundColor: "{colors.primary-strong}"
    textColor: "{colors.on-primary}"
  button-secondary:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.primary-strong}"
    rounded: "{rounded.control}"
    padding: "0.5rem 1rem"
    height: "2.75rem"
  button-quiet:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.primary-strong}"
    rounded: "{rounded.control}"
    padding: "0.5rem 0.75rem"
    height: "2.75rem"
  button-danger:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.error}"
    rounded: "{rounded.control}"
    padding: "0.5rem 1rem"
    height: "2.75rem"
  button-disabled:
    backgroundColor: "{colors.paper-sunken}"
    textColor: "{colors.ink-soft}"
  input:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    typography: "{typography.body}"
    rounded: "{rounded.control}"
    padding: "0.5rem 0.75rem"
    height: "2.75rem"
  input-disabled:
    backgroundColor: "{colors.paper-sunken}"
    textColor: "{colors.ink-soft}"
  nav:
    backgroundColor: "{colors.brand-navy}"
    textColor: "{colors.ink-on-dark-soft}"
    height: "3.5rem"
  nav-link-current:
    backgroundColor: "{colors.brand-navy}"
    textColor: "{colors.ink-on-dark}"
  badge-neutral:
    backgroundColor: "{colors.paper-sunken}"
    textColor: "{colors.ink}"
    typography: "{typography.small}"
    rounded: "{rounded.pill}"
    padding: "0.125rem 0.625rem"
  badge-success:
    backgroundColor: "{colors.success-tint}"
    textColor: "{colors.success}"
  badge-error:
    backgroundColor: "{colors.error-tint}"
    textColor: "{colors.error}"
  panel:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
    padding: "1.5rem"
  notice:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "0.5rem 0.75rem"
  notice-error:
    backgroundColor: "{colors.error-tint}"
    textColor: "{colors.error}"
  notice-success:
    backgroundColor: "{colors.success-tint}"
    textColor: "{colors.success}"
  notice-warning:
    backgroundColor: "{colors.warning-tint}"
    textColor: "{colors.warning}"
  notice-info:
    backgroundColor: "{colors.info-tint}"
    textColor: "{colors.info}"
  badge-warning:
    backgroundColor: "{colors.warning-tint}"
    textColor: "{colors.warning}"
  badge-info:
    backgroundColor: "{colors.info-tint}"
    textColor: "{colors.info}"
  visit-state-quiet:
    textColor: "{colors.ink-soft}"
    typography: "{typography.small}"
    rounded: "{rounded.pill}"
    padding: "0.125rem 0.625rem"
  visit-state-pending:
    backgroundColor: "{colors.info-tint}"
    textColor: "{colors.info}"
  visit-state-waiting:
    backgroundColor: "{colors.warning-tint}"
    textColor: "{colors.warning}"
  visit-state-active:
    backgroundColor: "{colors.selection}"
    textColor: "{colors.primary-strong}"
  visit-state-done:
    backgroundColor: "{colors.success-tint}"
    textColor: "{colors.success}"
  visit-state-missed:
    backgroundColor: "{colors.error-tint}"
    textColor: "{colors.error}"
  table-heading:
    textColor: "{colors.ink-soft}"
    typography: "{typography.meta}"
  table-row:
    height: "3.5rem"
  page-head:
    textColor: "{colors.ink}"
    typography: "{typography.title}"
  disclosure:
    textColor: "{colors.primary-strong}"
    typography: "{typography.label}"
    height: "2.75rem"
  state-note:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    typography: "{typography.small}"
    rounded: "{rounded.control}"
    padding: "0.75rem"
  dialog:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
    padding: "1.5rem"
    width: "32rem"
    shadow: "{shadows.overlay}"
  drawer:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    rounded: "{rounded.surface}"
    width: "26rem"
    shadow: "{shadows.overlay}"
  combobox-option-current:
    backgroundColor: "{colors.selection}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    height: "2.75rem"
  segmented-option-checked:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
  tab-current:
    textColor: "{colors.ink}"
    height: "2.75rem"
  provenance-ai-drafted:
    backgroundColor: "{colors.warning-tint}"
    textColor: "{colors.warning}"
    typography: "{typography.label}"
    rounded: "{rounded.control}"
  provenance-confirmed:
    backgroundColor: "{colors.success-tint}"
    textColor: "{colors.success}"
    typography: "{typography.label}"
    rounded: "{rounded.control}"
  citation:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.primary-strong}"
    typography: "{typography.label}"
    rounded: "{rounded.control}"
    height: "2.75rem"
  toast:
    backgroundColor: "{colors.paper-raised}"
    textColor: "{colors.ink}"
    typography: "{typography.small}"
    rounded: "{rounded.control}"
    shadow: "{shadows.overlay}"
  button-primary-dark:
    backgroundColor: "{colors.dark-primary}"
    textColor: "{colors.dark-on-primary}"
    rounded: "{rounded.control}"
    height: "2.75rem"
  panel-dark:
    backgroundColor: "{colors.dark-raised}"
    textColor: "{colors.dark-ink}"
    rounded: "{rounded.surface}"
---

# Design System: Clinic OS

## Overview

**Creative North Star: "The Clinic Ledger"**

Clinic Ops is a calm, trustworthy clinical workspace. Work happens on white
surfaces over a cool, light canvas. Tone and precise one-pixel rules separate
them; only what floats over the page casts a shadow. The Clinic Ops identity
supplies the ink: deep navy for every word, dark teal for every action, and
cyan reserved for the one thing that is current or selected. Workspace navigation
uses a navy rail or, on a phone, two navy bars. The brand
mark lives on it, so orientation is always visible without competing with the
task beside it.

The workspace is an Operate surface. Familiarity is the feature: every field,
button, status, table and panel uses the same vocabulary on every screen, every
interactive element ships with all of its states, and motion only confirms an
action. Loading is spoken in words and `aria-busy`, never in spinners.
Sign-in has two parts. From 64rem the logo, tiles and motto stay on the left
while the narrow form scrolls on the right. Below that width the tiles form
a strip above the form. Forced colors omit the artwork. Workspace screens
stretch to a wide measure for agendas and registries.

Version 2 (this revision) keeps every rule above and adds what a full
outpatient day needs: a navy **dark theme** for low-light rooms, a
**compact density** for desk work, status hues for **warning** and **info**,
a six-hue **data-visualization** palette, **motion tokens** for state
reveals, and a component library (dialog, drawer, combobox, date and time
picker, resource grid, command palette, announcer and toasts, tabs,
segmented control, editor shell, provenance badge, source citation, diff,
document viewer, chart) in which every component carries all thirteen SC-8
states. Theme and density are per-user preferences stored on the server
(`UserPreference`), never in the browser, and applied as `data-theme` and
`data-density` on `<html>` for signed-in pages.

**Key Characteristics:**
- Cool neutral canvas, flat white work surfaces, one shadow for what floats
- Navy text, dark-teal actions, cyan reserved for current and selected markers
- One shipped font in two weights, fixed rem scale, figures of one width
- Every primitive carries default, focus, disabled, loading, error and success
- Plain-language loading and status; no spinners, no decorative motion
- Light by default; a navy dark theme and a compact density on request, per
  user, with the same contrast floors

## Colors

Restrained strategy: cool neutrals, one action color, and cyan as a rationed
marker. Teal acts, navy informs, cyan marks the current place on navy, and
status colors only state.

### From the Clinic Ops brand pack

The brand pack gives cyan, teal, dark teal and deep navy. It has no neutrals
and no status colors, so this system adds them. Decision, implemented in
`static/css/clinic-os.css`:

- The neutrals are mixed from the brand navy: the canvas (`#f1f5f7`), the
  sunken tone (`#e7edf0`) and the rule (`#d3dde2`). Work surfaces are white.
  The neutrals share the hue of the ink, so teal is the color that stands out.
- Text ink is brand navy (`#0f2d3a`). The action color is brand dark teal
  (`#007a87`) with a derived darker hover (`#005f6b`). The navigation surface
  is brand navy.
- Success is green, error is red, warning is amber and info is blue. Each one
  is clearly apart from teal, so a result never looks like an action.
- Focus is navy on light surfaces and cyan on the navy navigation; both hold
  at least 9:1 against their surface and the 2px offset keeps the ring on the
  surrounding surface rather than the control.
- Cyan (`#00e5d0`) and teal (`#00b894`) fail text contrast on light surfaces,
  so they never carry text or boundaries there. At full strength they appear
  only on navy: cyan as the current-item bar, teal in the success badge.
  Selected rows on light surfaces take a pale teal tint (`#dcf0f2`).
- Secondary text is a navy-tinted gray (`#4a616c`) so hints read as the same
  ink family as headings. Control borders have their own lighter gray
  (`#667c87`), so a form reads as text first and as boxes second.

### Primary
- **Trust Teal** (`#007a87`): buttons, links, active borders, the loading
  border. White text on it reads at 5.1:1; as link text on the canvas it
  reads at 4.6:1.
- **Deep Teal** (`#005f6b`): hover and active for teal actions, links inside
  tinted regions, secondary-button text.
- **Signal Cyan** (`#00e5d0`): the current-page bar and focus ring on the navy
  navigation only. Never text, never a boundary on light surfaces.
- **Selection Tint** (`#dcf0f2`): background of a selected table row or
  current item on light surfaces; text on it stays navy.

### Neutral
- **Clinic Navy** (`#0f2d3a`): all primary text, headings, labels, control
  text, focus ring on light surfaces, navigation background.
- **Navy Gray** (`#4a616c`): hints, metadata, placeholder text, disabled
  control text (5.9:1 on the canvas).
- **Control Gray** (`#667c87`): borders of inputs, selects and other controls
  (4.4:1 on white, 4:1 on the canvas). Never text.
- **Paper** (`#f1f5f7`): page canvas and quiet-button background.
- **Raised Paper** (`#ffffff`): panels, inputs, notices, table body.
- **Sunken Paper** (`#e7edf0`): disabled controls, skeleton bars, neutral
  badges, muted table rows.
- **Rule** (`#d3dde2`): panel, header and table rules only; never a form
  control border.
- **Light Ink** (`#f2f7f8`), **Light Ink Soft** (`#b7cbd2`) and **Light Ink
  Muted** (`#7f98a1`): text on the navy navigation (current, default and
  unavailable items); **Navy Hover** (`#1b3f4d`) is the navigation hover fill.

### Status
- **Success** (`#2b6443` on `#e2f2e8`): verified fields, completed actions,
  success notices and badges; the brand teal `#00b894` marks success only on
  navy.
- **Error** (`#a3271b` on `#fde8e5`): error headings, inline errors, invalid
  control borders, error notices, danger-button text.
- **Pending**: neutral badge and sunken paper with a text label; loading never
  gets its own hue.

- **Warning** (`#7a4b00` on `#ffefcc`): stale data, conflicts waiting for a
  decision, held slots, AI drafts awaiting review. Never for errors.
- **Info** (`#1d5a8a` on `#e4eff8`): offline and informational notices,
  imported provenance. Never cyan: info is a deep blue that reads on paper.

### Data visualization
Six categorical hues, assigned in order and never reused within a chart:
Trust Teal (`#007a87`), Amber (`#b36b00`), Indigo (`#312a86`), Magenta
(`#c4337f`), Moss (`#3f6317`) and Umber (`#69442f`). Each holds at least 3:1
against paper and raised paper, and every pair stays at least 12 ΔE apart
under simulated protanopia, deuteranopia and tritanopia
(`tests/renewal/test_design_tokens.py`). Series also differ by marker shape
(circle, square, triangle, diamond, inverted triangle, bar), so color is
never the only carrier. Reference ranges are a flat Success tint band with a
dashed Success edge; out-of-range points get an Error ring and are counted
in the chart's text summary.

### Dark theme
Chosen per user, never by the operating system alone. Surfaces are
navy-derived: canvas `#0c181e`, raised `#14242c`, sunken `#1d313a`, rules
`#2b424d`, navigation `#081217` with a `#172a33` hover. Ink is `#e7eff2` with
a soft `#a6b9c2`; control borders are `#8099a4`. The action color lightens to
`#5cc8d3` (hover `#8adbe2`) with navy `#06222a` text on filled buttons; the
status hues lighten to `#92d6ac` success, `#f5a99f` error, `#f2c879` warning
and `#a9cdea` info on deep tints. Because every surface is navy, the focus
ring is cyan (`#00e5d0`) everywhere in dark, which keeps the Two-Ring Rule:
one ring per surface family. Data-viz hues shift to `#5cc8d3`, `#e0913f`,
`#9a87f5`, `#ef6f8e`, `#d8e062` and `#b9e8b0`. Navigation ink is unchanged.

### Named Rules
**The Navy Ink Rule.** Prose, labels, headings and data are always Clinic Navy
or Navy Gray. Teal, cyan, success and error colors are semantic and never
carry ordinary copy.

**The Cyan Ration Rule.** Full-strength cyan or teal appears only on the navy
navigation surface; on paper they exist as tints. Anything that must be
readable on paper uses Trust Teal or darker.

**The Two-Ring Rule.** One focus ring per surface: navy on paper, cyan on navy.
No component defines a third focus color.

**The Paired Theme Rule.** Every semantic color decided for light is decided
again for dark, and both meet the same floors: 4.5:1 for text, 3:1 for
control boundaries, focus rings and data-viz hues. The overlay shadow is
decided twice as well. A token added to one theme without the other is a
defect.

## Typography

**UI font:** IBM Plex Sans, Regular (400) and SemiBold (600). While it loads,
and for the characters it lacks, the browser uses Segoe UI Variable Text,
Segoe UI, system-ui or sans-serif.

**Character:** one shipped sans for everything, codes included, so every
computer shows the same shapes and breaks lines in the same places. Its I, l
and 1 cannot be confused in a dose or a code. Its figures all have one width,
so times, amounts, doses and codes line up.

**Files:** two unmodified WOFF2 files and their licence, in
`static/vendor/ibm-plex-sans/`. The licence reserves the font's name, so the
files are never subset, converted or renamed. `clinic-os.css` declares them,
and every document that links that sheet preloads them. The service worker does
not keep them. They hold Latin-1, which covers every character of the pt-BR
catalogue. A few symbols, such as the arrow in the duplicate-patient notice, and
some names use a fallback font.

### Hierarchy
- **Display** (600, 2rem, 1.2): one time or one amount per screen.
- **Title** (600, 1.5rem, 1.2): one per page, with tight -0.01em tracking.
- **Heading** (600, 1.125rem, 1.3): panel, section and table-caption headings.
- **Lede** (400, 1rem, 1.5): one introductory sentence in Navy Gray, for
  portal and public pages. Working screens open with the work; those that still
  have a lede lose it when they are rebuilt.
- **Body** (400, 1rem, 1.5): copy, inputs, buttons and table cells; prose
  measure at most 65ch. Pages with the left rail (`.has-rail`) use 0.9375rem
  from 64rem.
- **Small** (400, 0.875rem, 1.5): hints, badges and table notes.
- **Label** (600, 0.875rem, 1.4): field labels, navigation items, status
  titles; sentence case, never uppercase tracking.
- **Meta** (400, 0.8125rem, 1.5): details about a record, such as its version,
  source or receipt number. Table headings take this size at weight 600.
- **Micro** (400, 0.75rem): chart axis labels, which keep this size at every width
  of the drawing. At weight 600, the word under an icon in the phone's bottom
  bar, and there the visit in progress in the patient banner. Never for prose.

Titles and headings balance their lines. Below 48rem a field is never under
1rem, because iOS zooms the page when a smaller one takes focus.

### Named Rules
**The Two Weights Rule.** Text is 400 or 600. No other weight and no italic is
shipped, and `font-synthesis: none` keeps the browser from faking them.
Emphasis is weight 600, never a slant.

**The Fixed Scale Rule.** Sizes are fixed rem steps, not viewport clamps; the
workspace is read at a steady distance.

## Layout

All spacing derives from a 4px base (`--space-1` 0.25rem through `--space-8`
3rem). Three measures shape every page: narrow (36rem) for authentication and
other single-task forms, prose (44rem) for reading, and wide (80rem) for the
workspace. `main` uses the wide measure; a narrow form opts into
`.shell-narrow`, and gutters are 16px at 375px, 24px at 768px and 40px at
1280px. Beside the left rail (`.has-rail`) nothing stands above the page, so
`main` starts its content 24px from the top from 64rem and 16px below that. The
page uses `min-height: 100dvh`, never a fixed viewport height.

Panels stack vertically with `--space-5` between them; related controls sit
`--space-2` apart, fields `--space-5` apart, and actions gather in a row at
768px and above, stacked below it. No two controls touch: 8px (`--space-2`) is
the least between them, in a row, in a stack and between forms that follow each
other. Tables live inside a horizontally
scrollable, keyboard-focusable region so that columns keep their meaning at
320px without forcing the page itself to scroll sideways. The layout stays one
column at 200% zoom.

### Density
Two densities scale spacing inside work surfaces through `--density-*` tokens:
comfortable (default) and compact. Compact moves field and panel stacking from
`--space-5` to `--space-3`, table and grid cell padding from 0.375rem to
`--space-1` block and from `--space-3` to `--space-2` inline (a table row with a
button goes from 56px to 52px), panel padding from `--space-5` to `--space-4`,
and state-note padding from `--space-3` to `--space-2`. Notices, type sizes,
radii and targets never change.

**The Target Floor Rule.** No density shrinks a target below 44px
(`--control-height`); compact removes air, never reach.

## Elevation & Depth

Work surfaces are flat. White on the canvas marks work, sunken paper marks
inactive or placeholder material, and navy marks navigation. A panel or notice
is bounded by a single 1px Rule border, and a form control by a 1px Control
Gray border. A state change moves the border color (teal for loading and focus
context, error for invalid, success for verified) and adds no layer.

There is one shadow, `--shadow-overlay`. It belongs to what opens or stays
above the work: dialogs, the command palette, docked drawers, combobox lists,
toasts, the phone's bottom bar with the menu it opens, the list of clinics, and
the patient banner while it is pinned. In light it is two soft
layers of navy. In dark it is two layers of black, because navy does not show
on a dark canvas. Each of these surfaces also keeps its 1px border: forced
colors remove shadows, and the border is then the only edge.

A modal dialog and the command palette also dim the page with the **scrim**, a
flat navy at 55% (`rgb(15 45 58 / 0.55)`, dark `rgb(2 10 14 / 0.72)`) with no
blur. There is no glass, glow or gradient.

### Named Rules
**The Float Rule.** Only a surface that floats casts the overlay shadow.
Panels, tables, cards and notices stay flat in every state. A shadow never
communicates state; border color and text do.

## Shapes

Two radii: controls (inputs, buttons, notices, badges' rectangular kin) use
0.375rem, grouped surfaces (panels, dialogs, drawers) use 0.5rem, and only
inline badges are pills. Rules are 1px; emphasis rules (table header,
current-item bar) are 2px to 3px. Corners never mix scales inside one
component. Provenance badges and citation chips are rectangles at the control
radius, never pills, so they never read as status badges. Dashed borders mean
"not yet decided": empty states, AI drafts awaiting confirmation, held slots
and missing citations.

## Components

### Navigation
- **Rail:** on every page with a workspace, from 64rem, a navy column 14.5rem
  wide on the left edge (`.has-rail` on `<body>`). It is one window tall, stays
  in place while the page scrolls, and scrolls inside itself when the window is
  too short for it. From top to bottom: the logo, the clinic, the search, the
  destinations, then the account name with "Sair" at the foot. They share one
  left edge, and every target is at least 44px.
- **Below 64rem:** the same markup, in the same order, makes two bars of 56px.
  The top one leaves with the page and holds the mark, the clinic and the
  search. The parts that are no words are sized by the window too, so large text
  leaves the clinic room beside them. The bottom one stays, in reach of the thumb: the first four
  destinations, each a Micro word under its icon, then "Mais". Items are equally
  wide, or as wide as their longest word; larger text scrolls inside the bar.
  The bar reaches under a phone's home indicator (`viewport-fit=cover` and the
  safe-area insets), and only pages with a workspace ask for that. Pages without
  one (sign-in, the patient portal, refusals before sign-in) show only the logo,
  on top.
- **"Mais":** opens the remaining destinations and the account name with "Sair"
  as rows above the bar, for every role, so "Sair" has one place. It is a native
  `popover`: it needs no script, and Escape, a second tap or a tap outside closes
  it. While the current place is in it, "Mais" looks current (`data-current`) and
  says so (`aria-current="true"`).
  It is never over what the keyboard is on: it clears away while the focus is
  elsewhere. A link that a narrower window moves into it keeps the focus and
  keeps the list on screen. A browser without `popover` (iOS 16) has no menu, and
  its bar scrolls sideways through every item.
- **The foot of the page:** whatever else is pinned to the foot stands on
  `--shell-floor`, the height of the bar and, during a recording, of its
  indicator. `scroll-padding-block-end` stops a focused control above the bar,
  and the page ends above it. Browsers scroll no further than the caret's line of a
  text area, so after Tab, held or not, a script finishes the scroll: the whole
  field shows, or the line with the caret when it is taller than the room.
- **State of a capture:** while the clinician records, and on a phone also while the
  recording is paused, one short notice stays in sight: a mark (a red dot, or two
  bars), the words that name the state, and the way to the controls. On a phone it
  stands above the bottom bar. In a window lower than 40rem the bar ends the page
  while a capture is open, and the clinic's name keeps to one line, so that the
  allergy, the name and the state always show together. The words after the state
  end with dots when two lines are full.
- **Page beside the rail:** `.shell-content` holds the section row, the patient
  banner, `main` and the footer. The title, the first section's word, the
  patient's name and every column of the page start on one left edge, and the
  page is at most 90rem wide. A layout that needs the whole window starts at
  80rem, not 64rem, because the rail takes 14.5rem of it. A page zoomed with CSS
  still counts as a wide window, so a row that could run out of room also goes
  by its own width (the reception board, the prescription's facts and steps).
- **Logo:** the Clinic Ops compact dark lockup
  (`brand/clinic-ops-logo-compact-dark.svg`, 2rem tall, `alt=""` with a
  visually hidden "Clinic Ops" wordmark that forced colors reveal in place of
  the artwork).
- **Clinic context:** a "Clínica" label in Light Ink Soft over the clinic name
  in Light Ink at Label weight. In the rail the clinic's own logo, when it has
  published one, stands before them on a white ground. On a phone the name
  stands alone and wraps rather than lose a word; only where large text leaves few
  words to a line does it end after two lines, because the patient below needs the
  room, and the hint stays. With more than one clinic the
  context is a native `<details>` switcher: the summary adds a Small "trocar"
  hint, and the other clinics open in a floating Navy Hover panel with the
  overlay shadow. In the rail the panel is as wide as the items, so it never
  covers the page. An open panel clears away while the keyboard is on anything
  else, so it never hides the focus.
- **Destinations:** the items are the information architecture, in a fixed
  order and two groups. Care: Hoje, Agenda, Pacientes, Caixa clínica,
  Mensagens. Management: Financeiro, Operações, Automações, Relatórios,
  Configurações. Each one has its icon, before the word in the rail and in the
  menu, above it in the bottom bar. In the rail a 1px Navy Hover rule opens the
  second group when something precedes it. They come
  from one registry (`apps/core/navigation.py`) and appear only when the
  feature is delivered, the user's permission bundle grants it and the route's
  own guard would open it; an undelivered destination is never a placeholder.
  A destination leads to its first place the user may open.
- **Agenda entry:** the first delivered item, linking to today's agenda of the
  current clinic, with a `.nav-badge` carrying "hoje" and the clinic-local
  date so the day is unambiguous across time zones. The bottom bar has no room
  for a badge.
- **Search trigger:** after the clinic context, a bordered navy item with the
  search glyph and "Buscar"; from 48rem it adds a `Ctrl K` key hint, and below
  that only the glyph shows and the word is its name. It is a
  link to the palette page (the no-JavaScript baseline) that opens the command
  palette in place when scripts run.
- **Section row:** when the current destination has more than one open place
  (Agenda and Disponibilidade; Pacientes and Consentimentos), a row of link
  tabs on paper sits above the page title, the current place with the Trust
  Teal bottom rule. A single place renders no row. Beside the rail the row
  wraps. Below 64rem it is one row that scrolls sideways, so the title keeps its
  height; where the browser can, it opens at the current place.
- **Footer:** Small Navy Gray text on paper above a 1px Rule; its links
  ("Preferências de exibição") keep the 44px target like every shell item.
- **Default / hover:** Light Ink Soft text; hover fills Navy Hover.
- **Current:** `aria-current="page"`, Light Ink text on Navy Hover and a cyan
  icon, in the rail, the bar and the menu. Forced colors underline it.
- **Focus:** 2px cyan ring, 2px offset. In the bottom bar and its menu the ring
  is inside the item, because the screen ends beside it.
- **Disabled:** `role="link" aria-disabled="true"` without `href`, Light Ink
  Muted text, no pointer.
- **Loading:** `aria-busy="true"` or the HTMX request class on the item shows
  its `.nav-progress` text and a progress cursor.
- **Error / success:** a `.nav-badge` count or word on the item, error tint on
  error, brand teal with navy text on success. Badges carry words or counts,
  never a bare dot.
- **Print:** paper leaves out the navigation, the section row, the footer,
  toasts and the patient banner's buttons. The page opens with the clinic that
  issued it: its published logo, name, e-mail and phone, or its registered name
  for a role that may not read them. Paper is light in both themes.

### Page head
- **Structure:** `<header class="page-head">` holds the `h1` and, when the page
  has them, `.page-head-context` (a date, a count, the clinic or the kind of
  page), `.page-head-status` (one quiet Meta line) and `.page-head-tools` (search
  or filters, then the one primary action). This is the order in the markup, on
  screen and for the keyboard. It is a CSS pattern, not an include, and it lives
  in `clinic-os-components.css`: a page outside the workspace and the portal
  links that sheet.
- **Layout:** one row on a shared baseline, 16px between its parts and 16px under
  it. The tools stand at the end of the row. What does not fit its own width
  wraps, at any zoom, and tools that wrap start at the left edge under the title.
- **Title alone:** the same height and the same space below as a bare `h1`.

### Fields
- **Style:** visible label above, without a colon, white control with a 1px
  Control Gray border, 0.375rem radius, 44px high like a button, hint below in
  Small Navy Gray, errors below the hint in Error.
- **Parts:** `includes/field.html` lays out one bound field.
  `includes/field_errors.html` prints only its errors, for a template that lays
  out its fields by hand. A group (radio buttons, a checkbox list) is a
  `fieldset` with a `legend`; a `label` always points at one control.
- **Hover:** border moves to Deep Teal.
- **Focus:** navy ring; border unchanged.
- **Disabled:** sunken paper fill, Navy Gray text, Rule border, not-allowed
  cursor. Read-only keeps the border and takes the paper fill.
- **Loading:** `aria-busy="true"` on the field shows its `.field-progress`
  text and a Trust Teal border while a server check runs.
- **Error:** `aria-invalid="true"` or `.field--error`; Error border and a
  `.field-error` message that starts with the alert glyph and names the fix. A
  list Django prints itself (`.errorlist`) has the same color and size, without
  the glyph.
- **Success:** `.field--success`; Success border and a `.field-success`
  confirmation.

### Actions
- **Shape:** 0.375rem radius, 44px minimum height, 0.5rem by 1rem padding,
  body size, weight 600, wrapping text.
- **Primary:** Trust Teal fill, white text; hover and active Deep Teal; active
  translates 1px down.
- **Secondary:** white fill, Deep Teal text and Trust Teal border. **Quiet:**
  paper fill, Deep Teal text, no border. **Danger:** white fill, Error text
  and border; hover fills Error tint.
- **Focus:** navy ring at 2px offset on every variant.
- **Disabled:** sunken paper fill, Navy Gray text, Rule border, on every
  variant and even while the pointer still hovers (a held submit keeps its
  disabled look, never its hover tint).
- **Loading:** the containing form or `.actions` sets `aria-busy="true"`; the
  submit button is disabled and the adjacent `.htmx-indicator` text appears.
- **Error / success:** an `.action-outcome` message beside the action, in
  Error or Success, for actions that complete inline.
- **Spacing:** `.actions` keeps 0.75rem between its controls. Forms and rows that
  stack, buttons that follow each other in a form, and everything in an
  `.auth-card` keep at least 8px.

### Status
- **Notice (`.feedback`):** as wide as its text and at most 65ch, 0.5rem by
  0.75rem padding, 0.375rem radius, 1px border, white fill, a title when it needs
  one. Error tone takes Error border, tint and text with `role="alert"`;
  success tone takes Success border, tint and text with `role="status"`; warning
  and info take their own; loading (`aria-busy`) takes a Trust Teal border and a
  progress cursor; muted tone uses sunken paper for unavailable outcomes.
- **Error summary:** a notice at the top of a form or beside it, as wide as the
  form. It is `tabindex="-1"` with `data-focus-error` and `autofocus`, so it
  receives focus after an invalid submit with or without JavaScript, and shows
  the navy ring. `includes/error_links.html` leads from it to each visible field
  with an error, beside the general errors and never instead of them; these, and
  the errors of hidden fields, are plain text, because there is nowhere to go.
  Tab goes from the summary through its links to the first control. A followed
  link stays in the address, so every form on such a page has an `action`;
  without one the next refusal would return to the old field, not to the
  summary. A question that an answer hides takes its link with it
  (`includes/error_link.html`).
- **Badge (`.badge`):** pill, Small size, weight 600, tabular numerals, always
  carrying a word or count: neutral (sunken paper), success (Success tint),
  error (Error tint), pending (sunken paper with Navy Gray text), muted (paper
  with Navy Gray text and Rule border). The state of a visit is never one of
  these: it has its own scale.

### Visit scale
One word, one tone and one glyph for each state of a visit, wherever a screen
shows one. `includes/components/visit_state.html` prints them as a badge. The
`visit_state` tag behind it gives the same three to a part that is not a badge,
such as a grid slot.

| Status | Word | Tone (`visit-state--…`) | Ink and tint | Glyph |
| --- | --- | --- | --- | --- |
| requested | Solicitada | pending | Info on Info tint | clock |
| held | Reservada | pending | Info on Info tint | clock |
| scheduled | Agendada | neutral | Navy Gray, no tint | agenda |
| scheduled and past its start | Atrasada | missed | Error on Error tint | clock |
| arrived | Aguardando | waiting | Warning on Warning tint | clock |
| in_progress | Em atendimento | active | Deep Teal on Selection Tint | user |
| completed | Concluída | done | Success on Success tint | check |
| no_show | Faltou | missed | Error on Error tint | close |
| cancelled | Cancelada | off | Navy Gray, no tint, struck through | close |
| expired | Expirada | neutral | Navy Gray, no tint | close |

- **Without color:** no two states share a word, and the 16px glyph stands
  beside it. In forced colors every state has the same ink and outline. The word
  is there once, so a screen reader says it once.
- **In a column:** a state without a tint keeps the padding of the others, so
  glyphs and words line up. A state never wraps.
- **Late:** "Atrasada" is worked out when a staff screen is read
  (`Appointment.is_late`) and never stored. Patients, reports, filters and the
  API show the stored state, so a patient never reads it.

### Disclosures
- **Disclosure (`.disclosure`):** a native `<details>`, so it opens by keyboard
  and without JavaScript. The summary is 44px high, Deep Teal at Label weight,
  behind a chevron that turns down when it is open; it has no border. Hover
  underlines it. The chevron keeps saying open or closed in forced colors.
- **Chip (`.chip-disclosure`):** a badge as the summary and a sentence under it,
  for "Simulação". It never holds something a person has to know before acting:
  a safety notice stays in view. In a page head it stands last before the tools
  and opens in place, so nothing beside it moves.

### Tables
- **Structure:** `.table-scroll` region (`role="region"`, labelled by the
  caption, `tabindex="0"`) around a `.table` with a caption in Heading style.
  Where the page title already names the table, the caption takes
  `.visually-hidden` and still names it to a screen reader. A column of actions
  has a hidden heading.
- **Rows:** one line per record, first lines on one baseline, with a 1px Rule
  under each and under the headings; no stripes, and no box around a table
  inside a panel. A row with a button is 56px high, 52px in compact density,
  with its rule. Headings are Meta size at weight 600 in Navy Gray. Words stay
  whole: a wide value scrolls the region, not the page.
- **Amounts and counts:** `.num` on the heading and on its cells aligns them
  right on one line, in figures of one width.
- **Records (`.table--records`):** the last cell, the action, stands at the
  right. Below 48rem an ordinary record is two lines: the row header beside the
  action, whose label is Small, then the other cells in Meta Navy Gray across
  the full width, with `.num` at the right. Below 24rem a label of two words
  takes two lines inside the same 44px, so the name keeps one line at 320px. A
  long name wraps, a fact that does not fit takes another line, and nothing is
  cut. The headings become visually hidden, never `display: none`, and the
  markup spells out `role="table"`, `rowgroup`, `row`, `columnheader`,
  `rowheader` and `cell`, because an element that changes display can lose its
  role.
- **Ledgers:** availability groups its rows by physician (caption and count) and
  clinic-local day (`scope="rowgroup"`): paper day headers separate white
  time-range rows. Below 48rem the range stays together above its full-width
  retirement action; explicit table roles preserve semantics when rows become
  flex containers. The action's hidden context names the range, day and
  physician. Refused retirement marks only the affected row and never implies
  cancellation.
- **Agenda list:** the same ledger read by time, one 56px row for each visit:
  the clinic-local range in tabular numerals, the patient, the physician, the
  visit state and the actions. "Reagendar" and "Cancelar" stay in the row as
  quiet links and the next step is its one outlined button; a row that offers
  nothing says nothing there. Closed visits (`.table-row--muted`) are the only
  tint. The week opens each clinic-local day in words. The list answers to its
  own width, not the window's: columns with headings from 68rem, the physician
  under the patient from 60rem, two lines from 34rem, and on a phone time and
  state, then who, then the actions. A name wraps even mid-word, so the actions
  never leave the screen.
- **Agenda page head:** shared by the list and every board. The title, icon
  links to the previous and next period, a quiet "Hoje", the period ("sexta, 25
  de dezembro" or "Semana de … a …") with a success badge "hoje" when it holds
  today, "Agendar consulta" as the one filled action for whoever may book, and
  the views as one segmented row whose current item carries
  `aria-current="page"` (underlined in forced colors). The list leads to Dia,
  Semana, Mês and Grade; the boards to Dia, Semana, Mês and Lista. Every step is
  a state-free link. On a phone the period stands beside the title.
- **Agenda board:** the resource grid page. Under the page head a
  filter toolbar (Unidade, Profissional, Sala ou equipamento, Tipo de
  atendimento, Situação) posts to the server and keeps no state in the URL,
  beside a "visões salvas" disclosure whose items are Open and Remove buttons.
  The month view is a seven-column table that fits a 375px phone: each day of
  the month is a link to its day grid with the number of visits in a badge; days
  outside the month are sunken paper and today is the one filled day number. Holds
  awaiting
  confirmation sit above the grid as a dashed Warning panel with Confirm and
  Release buttons, and one about to lapse adds a "Reserva expirando" warning
  badge. A remote change refetched by realtime raises a Stale state note with a
  Dismiss action, outside the refetched region.
- **Focus:** row actions are links or buttons with the navy ring; the scroll
  region itself shows the ring when focused.
- **Selected:** `.table-row--selected` takes Selection Tint. **Muted
  (disabled):** `.table-row--muted` takes sunken paper and Navy Gray text for
  rows that accept no action.
- **Loading:** `aria-busy="true"` on the table shows `.table-progress` text in
  the caption and renders `.skeleton` bars in sunken paper (no animation).
- **Error / success:** `.table-row--error` and `.table-row--success` tint the
  row and carry a badge in the status cell. **Empty:** `.table-empty` states
  what would appear here and how to add it; when the empty state has a next
  step, it also carries the action as a secondary button.
- **Row actions:** a row's button or link shows a short visible verb
  ("Agendar consulta") and appends the row's name in `.visually-hidden` so
  every action has a distinct accessible name when tabbing.
- **Charges:** when the records container is at most 44rem wide, the patient
  and amount come first, followed by the date and state. A long name or
  enlarged text can push the amount onto its own line.
- **Stacked (below 48rem):** the patient list turns each row into a block: the row header as the
  first line, each data cell prefixed by its column label from `data-label`, the
  action full width, with the same explicit roles. Other tables keep the scroll
  region, except the agenda list (above) and the booking screen's offered
  windows, which become one block per window (physician, then day · hours).

### Panels
- **Shape:** 0.5rem radius, 1px Rule border, white fill, 1.5rem padding, last
  child without bottom margin.
- **Focus:** a panel that is a focus target (`tabindex="-1"`) shows the navy
  ring; a panel containing a focused control moves its border to Trust Teal.
- **Disabled:** `aria-disabled="true"` or `.panel--disabled`; sunken paper
  fill and Navy Gray text for a step that is not yet available.
- **Loading:** `aria-busy="true"`; Trust Teal border, progress cursor and a
  `.panel-progress` line.
- **Error / success:** `.panel--error` and `.panel--success` move the border
  and heading color to the status hue.

### Installable shell
- **Manifest:** `manifest.webmanifest` names the app "Clinic Ops", standalone
  display, paper background and navy theme color, with 192/512 "any" and 512
  maskable PNG icons plus the SVG mark, all rasterized from the brand symbol.
- **Worker:** `/sw.js` caches only exact URLs in the shell's digest-covered
  static asset list, using an anonymous-v2 cache namespace that retires the
  earlier policy. Only same-origin `/static/` GET requests with
  `credentials: "omit"` and no Authorization, Cookie or Proxy-Authorization
  header can use the cache; precache and stored requests are newly constructed
  anonymous requests without caller headers. Cookie-capable requests remain
  network-only, even when their Cookie header is hidden by the browser.
  Extra query variants and unlisted static files are not cached. Documents,
  navigations, product routes and any `no-store` or `private` runtime response
  are never stored, so offline reloads fail closed instead of replaying
  clinical content. Anonymous allowlisted static fetches still work offline.

### Component library (v2)
Every component is a template include in `templates/includes/components/`
with its signature in the include's header comment (mirrored in
`templates/AGENTS.md`), styles in `static/css/clinic-os-components.css`
loaded per page, and, where it needs one, a strict plain script in
`static/js/components/`. Every include accepts `state` with the SC-8
vocabulary: default, hover, focus, active, disabled, loading, error, success,
empty, stale, conflict, permission-denied, offline. Component-level states
speak through one **state note** (`includes/components/state.html`): an
icon, a Label-weight title and one sentence in the state's tone (error in
Error, success in Success, stale and conflict in Warning, offline in Info,
permission-denied and disabled on sunken paper, empty with a dashed Control
Gray border). Empty, loading, no permission and offline each have a default
title and a glyph of their own; a page passes a title that says more. Errors use
`role="alert"`; every other state `role="status"`.
Landmark components (drawer, editor, document viewer, resource grid, chart
table) accept `name_context`, an element id appended to their accessible
name, so a page that repeats one keeps every landmark name unique.

- **Dialog:** native `<dialog>` opened with `showModal()` for decisions only
  (keep or discard, confirm a consequence); raised paper, surface radius,
  flat scrim, danger tone moves the border and title to Error. Focus is
  trapped by the browser and returns to the opener.
- **Drawer:** non-modal context panel, bordered raised paper; docks at the
  inline end from 64rem, reveals with the reveal motion; Escape closes and
  returns focus to its toggle. Without JavaScript it renders in flow.
- **Combobox:** ARIA 1.2 editable combobox with a listbox; the current
  option takes Selection Tint and an inset focus-colored outline; async
  search POSTs the term (never a URL) and speaks counts in a status line.
  A confirmed patient selection shows name, age and masked CPF in a Success
  line before anything binds to it; editing or clearing the text drops
  both the submitted choice and that confirmation at once.
- **Date and time picker:** DD/MM/AAAA and 24-hour HH:MM text inputs are the
  source of truth; the calendar grid is pt-BR, starts on Sunday, marks today
  in the clinic time zone with a border, the chosen day with a Trust Teal
  fill, and days outside bounds struck through. Every day is a 44 x 44
  target: below 22.5rem the open calendar becomes a popover spanning the
  viewport width instead of shrinking its days.
- **Resource grid:** resources by clinic-local time in CSS grid with the ARIA
  grid pattern and one roving tab stop. Booked slots on Selection Tint, held
  slots dashed Warning, conflicts on Error tint, completed on Success tint,
  unavailable cells on sunken paper. Record selection uses native POST
  buttons, never identifier-bearing URLs; moving enhances those buttons with
  a dialog and is never drag-only. A professional's time in another unit is
  a sunken cell reading "Ocupado (outra unidade)" with no patient, unit or
  service detail; a free cell the user may book opens the booking dialog
  (click or Enter), and the move dialog adds a slot finder for other days and
  only the lifecycle actions that appointment allows.
- **Command palette:** Ctrl+K / Cmd+K opens a modal combobox of destinations
  and actions grouped under Label headings; keys shown as `<kbd>` on paper.
  In the shell it searches the server (POST, never a URL): destinations,
  actions and saved views the user may open, and patients by exact full name
  only. A patient row carries an opaque token, never an identifier; choosing
  it pins the patient in the banner. Enter opens, arrows move, Escape closes
  the list and then the palette, and focus returns to the opener.
- **Patient banner:** raised-paper strip under the navigation whenever a
  patient is in context, bounded below by a 1px Rule. From 48rem it is pinned
  (sticky) and the page's scroll padding keeps focused fields clear of it. A phone
  on its side (below 64rem wide and 30rem tall) does not pin it: with the bottom bar
  it would leave no room for the page.
  Below 48rem it stays in flow at the top of every page and takes two lines: the
  name and the age, then the indicators, the allergy first, with a cross at the
  end that closes it and keeps "Fechar paciente" as its name. A long name or
  more indicators wrap and are never cut. A role with more patient actions has
  them on a line below, the cross still last. Without an indicator the cross
  stands beside the name. Where the banner itself has little room, because the text
  is large or the window is low, the eye finds the allergy first and then the name
  the patient goes by; the age, the legal name, the other indicators and the
  buttons follow and may go on below the window. Only the visual order changes. The
  allergy stays at the top until the banner has gone, so it never leaves before the
  name. In a window too low for both, the banner lies over the bottom bar, which is
  back with the first scroll or the keyboard.
  Identity first: the social name when recorded (then "Nome de registro"),
  the name at Heading weight in body size, then age in completed years and
  masked identifiers in Small Navy Gray. Indicators are worded badges: the
  active allergies by name in the Error tint ("Alergias: Dipirona e mais 2"; a line
  that does not hold them all opens the list), or their assessment (Warning when
  not assessed, muted when none is documented), shown only to a physician who may
  read the history, on a visit and in the record, never inferred; "Atendimento em
  andamento" (Info; on the consultation, which is that visit, it leaves its room to
  named allergies and stays for a screen reader), delegate context and restricted
  record (Warning with a lock glyph). Patient
  actions are quiet buttons ending in "Fechar paciente". The banner never
  reaches the page title, a URL, a toast or browser storage, and a record
  page for another patient suppresses it rather than show a mismatch.
  Switching or closing with unsaved changes opens a danger dialog ("Manter
  este paciente" / "Descartar e trocar"); nothing is retargeted.
- **Announcer and toast:** one polite and one assertive live region per page
  plus a toast stack at the inline end, above the phone's bottom bar; toasts are
  bordered raised paper in
  their tone, stay until dismissed (no timers) and never carry clinical
  content.
- **Tabs:** Label-weight items with a 3px Trust Teal bottom rule on the
  current tab; in-page panels upgrade to the ARIA tabs pattern, server
  routes use links with `aria-current="page"`. The patient record has eleven:
  six in the row and five behind a "Mais" disclosure at its end, which opens a
  second row in place and is named after the section on show ("Mais:
  Documentos"). The shortcut caps stand on the tabs' upper edge while the row
  has the focus, so nothing moves. A row of 56rem or more keeps a plain "Mais" on
  it in a wider substitute font: a name takes two lines of its 44px before the row
  takes a second line. A "Mais" named after its section is longer and takes a line
  of its own, as it always did, so what it opens never lies over a name. Below
  48rem a select replaces the row, and the
  vitals follow it without repeating their heading, which stays for screen readers.
  There the way back to the patients yields the same way beside the title.
- **Segmented control:** native radios in a bordered track that each option
  fills; the checked option is raised paper with a Trust Teal border, never
  color alone.
- **Editor shell:** titled sections of plain text with one save indicator
  (all saved, saving, unsaved, not saved, offline, changed elsewhere, newer
  version). A dirty section's field gets a 3px inline-start rule. A
  focused field is scrolled fully into view (browsers only reveal the caret
  line), so its focus ring is never below the fold. The server decides
  every save; nothing is stored in the browser.
- **Provenance badge:** reported (speech glyph), observed (eye), imported
  (Info), AI draft (dashed Warning) and confirmed (Success); the kind is
  always written out.
- **Source citation:** a numbered chip linking to the supporting source span;
  the current citation takes a 2px Trust Teal border; missing, restricted
  and withdrawn sources are dashed and inert, so uncited text stays visible.
- **Diff viewer:** unified lines with +/− markers, `<ins>`/`<del>` and
  hidden "Adicionado/Removido" words on Success and Error tints.
- **Document viewer:** titled frame, page and zoom status, zoom steps of
  100/125/150%, a sunken canvas holding a raised page, and a list of region
  anchors that outline their region in Trust Teal.
- **Chart:** server-rendered SVG trend (`apps/core/charts.py`) with a text
  summary, a legend that names every series and the reference range, and a
  "Ver dados em tabela" disclosure holding the same rows as a table. The image
  holds two drawings, a wide one from 25rem up to 34rem and a narrow one for a
  phone. Their lines scale; their text stays at Micro size. Dates on
  the axis read "25/12", or "25/12/26" when the points fall in more than one
  year, with the hour only when points share a day, under the date in the narrow
  drawing. The first and the last date always show, and between them as many as
  fit without touching. The table and each point's own text keep the full date
  and time. In the patient record the newest value of the kind on show stands before
  its trend: the number in Title size, its time in the same ink at body size, and
  its own source. Systolic and diastolic pressure stand side by side only when they
  were measured at the same moment. Otherwise the newer one leads, and the other
  one follows below a rule, smaller, as "Anterior" after its date in words.

Motion: state reveals (drawer, toast) animate opacity over `--duration-2`
(160ms) and transform over `--duration-3` (240ms) with the shared ease-out;
color and border changes keep `--duration-1` (120ms). Reduced motion removes
all of it. Focus rings are never transitioned.

### Primitive showcase
A DEBUG-only route renders every primitive and component in every SC-8 state
with inert, synthetic content, the page head and the disclosures in each of
theirs, the whole visit scale and a table of records, plus stress cases (long
labels, error summary, locale wrapping) so responsive, keyboard, forced-colors
and reduced-motion evidence is captured from real CSS. It never contains a
secret, a real name or a QR code.

## Website

The public website and help center (`templates/website/`,
`static/css/clinic-os-website.css`, todo 70) are Persuade and Read surfaces
inside this same world. They take the paper, the navy, the rules and the
semantic color tokens unchanged, and add no color, shadow, gradient, glass,
motion or font file. What changes is scale and rhythm, through tokens scoped
to `.site`:

- **Introductions** (400, `--text-intro` 1.125rem): the sentence under a title
  or a section heading, and the claim beside each picture. At 1rem it looks
  light under a display title.
- **Display** (600, `--text-display` 2.25rem, 3rem from 48rem, 3.5rem from
  64rem; leading 1.08; tracking -0.022em): one per page, the page's promise.
- **Display 2** (600, `--text-display-2` 1.625rem, 2rem from 48rem): section
  headings.
- **Section rhythm** (`--site-section`): `--space-8` vertical padding,
  growing to 4rem from 48rem; width `--site-width` 76rem; gutters 16, 24 and
  40px like the workspace.
- **Navy band:** the navigation (the compact dark lockup, the accessibility
  symbol with the word "Acessibilidade", four links and a bordered "Entrar")
  and one security band on the home page. Cyan appears only there, as the
  current-page bar and the 3px rules over the pillars. The accessibility link
  stands beside the logo on a phone, on every page, and opens the block with
  the way to report a barrier on the contact page.
- **The product as the picture:** the home page shows the real reception under
  its headline, both whole in the first window at 1440x900 and 390x844, then
  one crop each for the agenda, the arrivals and the record, beside the claim
  it supports. Every picture is a capture of the shipped screen in the light
  theme with synthetic data, never drawn or retouched. It carries the caption
  "Dados fictícios", a text alternative that says what it shows, and its
  `width` and `height`. Below 48rem the page loads a capture of the phone
  screen, so its words stay readable. All pictures of one page weigh at most
  300 KB. When one of these screens changes, take its captures again.
- **Tiles:** one band of `brand/clinic-ops-tiles.svg`, in whole rows, behind the
  head of the reception picture. It is decoration, so it stays off paper and
  out of forced colors, and no other section repeats it.
- **Real vocabulary as illustration:** the AI review story is built from
  product badges, the dashed "not decided yet" border and the success tint,
  with fictional content and a caption saying so. There is no stock
  photography, testimonial or metric.
- **Headings** say what the reader gets. No slogans in pairs.
- **Read pages** (security, guides) keep the 44rem prose measure. On wide
  screens a sticky contents list or an aside sits beside them. Help steps show
  the screen's real title and the control's real label in a teal-bordered
  chip.
- **Brand board** (`/brand/`): the supplied mark and compact lockup as they
  are, the five brand colors through their tokens, the type specimen and the
  pt-BR taglines. No new logo or artwork.

The site is light only (the dark theme is a signed-in preference), and every
standalone link keeps the 44px target floor.

## Do's and Don'ts

### Do:
- **Do** reference semantic tokens (`--color-primary`, `--space-4`,
  `--radius-1`) in every rule; raw values live only in `:root`.
- **Do** give every interactive primitive its default, focus, disabled,
  loading, error and success treatment before using it on a screen.
- **Do** speak loading in words with `aria-busy`; keep `role="alert"` for
  errors and `role="status"` for everything else.
- **Do** keep 44px targets, visible labels, `aria-describedby` hints and
  errors that name the recovery.
- **Do** move focus to the answer after a submit that stays on the page:
  `autofocus` plus `tabindex="-1"` on the error summary or the result status
  line (HTMX honours it after a swap, the browser on a native response).
- **Do** keep authentication and single-task forms in the narrow measure and
  workspace content in the wide measure.
- **Do** put cyan only on navy; on paper use its tint. In the dark theme every
  surface is navy, so cyan is the focus ring and marker there too.
- **Do** give every component all thirteen SC-8 states through its `state`
  argument and the shared state note before a screen uses it.
- **Do** show the state of a visit with `visit_state.html`; its word, tone and
  glyph have no second home.
- **Do** decide every new color for both themes and prove it in
  `tests/renewal/test_design_tokens.py`.
- **Do** keep theme and density server-side (`UserPreference`); the browser
  never stores them.

### Don't:
- **Don't** add a color outside the frontmatter without updating this file
  first.
- **Don't** give the overlay shadow to a surface that does not float, or add
  a second shadow, gradients, glass, glow, spinners or decorative animation.
- **Don't** put a kicker or eyebrow above a heading. The title comes first, and
  what a reader still needs to know goes in the context line after it.
- **Don't** hide a safety, simulation or legal statement that matters before an
  action behind a disclosure.
- **Don't** use cyan, teal or Rule color as text or as a form-control border on
  paper.
- **Don't** convey status with a bare colored dot; badges carry a word or a
  count.
- **Don't** nest a panel inside a panel or use a modal where an inline notice
  works.
- **Don't** shrink a target below 44px in compact density.
- **Don't** pin anything to the foot of a staff page at a fixed distance; it
  stands on `--shell-floor`.
- **Don't** let a toast, announcement or state note carry clinical content,
  patient names or identifiers.
- **Don't** convey a chart series, diff change or provenance by color alone.
