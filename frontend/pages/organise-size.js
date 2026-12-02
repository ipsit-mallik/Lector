// Organise pages' thumbnail size (docs/DESIGN_SYSTEM.md § "Organise pages" →
// "Thumbnail size"): the toolbar's slider, Ctrl + mouse wheel over the grid,
// and the size remembered as a setting (Api.set_organise_thumb_size).
//
// It has to stay smooth on a long scanned document, so a change does as
// little as there is:
// * one CSS variable on the grid (--thumb-size) sizes every cell and every
//   image (organise.css); no code runs per cell, nothing is drawn again and
//   Python is never asked (each thumbnail was drawn once at the largest size,
//   organise-thumbs.js);
// * input only records the size wanted; it is applied at most once per
//   animation frame;
// * the page being worked on stays where it is on screen as the grid reflows
//   (organise-grid.js's anchorCell): its top is read before and after, and
//   the scroll moves by the difference.
// No transition on any size: the grid follows the pointer, it never catches up.
"use strict";

// The width of a portrait page in the grid, in CSS pixels (Python's
// settings.ORGANISE_THUMB_SIZE_*, which also arrive with the preferences).
const ORGANISE_THUMB_SIZE = { min: 80, max: 220, initial: 122 };
// A mouse notch (100px of wheel) changes the size by about 12px.
const ORGANISE_WHEEL_PX_PER_SIZE_PX = 8;
// The size is stored this long after the wheel stops (the slider's is stored
// when it is let go).
const ORGANISE_SIZE_SAVE_DELAY_MS = 500;
// One gesture keeps one page in one place: a change this soon after the last
// continues it (a fresh one picks the page to keep again).
const ORGANISE_SIZE_GESTURE_MS = 400;

// `anchor()` is the cell to keep in place; `onResized()` runs after each
// change (a drag under way measures again); `save(size)` stores the size.
function createOrganiseSize({ grid, scroller, input, anchor, onResized = () => {}, save = () => {} }) {
  let limits = { min: ORGANISE_THUMB_SIZE.min, max: ORGANISE_THUMB_SIZE.max };
  let shown = ORGANISE_THUMB_SIZE.initial;
  let wanted = shown;
  let wheelDelta = 0;
  let frame = 0;
  let saveTimer = 0;
  // The page kept in place during a gesture and where it is to stay (its top
  // in the viewport when the gesture began), and when the gesture last moved.
  let held = null;
  let heldAt = 0;
  // The scroll position this module last set: any other is the reader
  // scrolling, which ends the gesture's hold. `adjusting` while it sets one
  // (a scroll event may come at once).
  let scrolledTo = null;
  let adjusting = false;

  const clamp = (value) => Math.min(limits.max, Math.max(limits.min, Math.round(value)));

  function draw(size) {
    grid.style.setProperty("--thumb-size", `${size}px`);
    shown = size;
  }

  function showOnSlider() {
    if (Number(input.value) !== shown) input.value = String(shown);
    paintRangeFill(input);
  }

  // Wheel movement too small to change the size by a whole pixel is kept
  // until it does, and what a rounded step didn't use is kept too; at either
  // end it is dropped, so turning back answers at once.
  function wheelTarget() {
    const raw = shown - wheelDelta / ORGANISE_WHEEL_PX_PER_SIZE_PX;
    const next = clamp(raw);
    if (raw <= limits.min || raw >= limits.max) wheelDelta = 0;
    else wheelDelta += (next - shown) * ORGANISE_WHEEL_PX_PER_SIZE_PX;
    return next;
  }

  // A size set outright (the slider, its reset, the stored size): wheel
  // movement still owed is dropped, else the next frame would apply it in
  // place of that size.
  function setWanted(value) {
    wheelDelta = 0;
    wanted = value;
  }

  function apply() {
    frame = 0;
    if (wheelDelta) wanted = wheelTarget();
    const size = clamp(wanted);
    if (size === shown) {
      showOnSlider();
      return;
    }
    const now = performance.now();
    if (!held || !held.cell.isConnected || now - heldAt > ORGANISE_SIZE_GESTURE_MS) {
      const cell = anchor();
      held = cell ? { cell, top: cell.getBoundingClientRect().top } : null;
    }
    heldAt = now;
    draw(size);
    // Against where the page was when the gesture began, not where the last
    // frame left it: whole-pixel scrolling then never adds up to a drift.
    if (held) {
      adjusting = true;
      scroller.scrollTop += held.cell.getBoundingClientRect().top - held.top;
      adjusting = false;
      scrolledTo = scroller.scrollTop;
    }
    showOnSlider();
    onResized();
  }

  scroller.addEventListener("scroll", () => {
    if (!adjusting && scroller.scrollTop !== scrolledTo) held = null;
  }, { passive: true });

  function schedule() {
    if (!frame) frame = requestAnimationFrame(apply);
  }

  function saveSoon() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => save(clamp(wanted)), ORGANISE_SIZE_SAVE_DELAY_MS);
  }

  bindRangeSlider(input, null, {
    onInput: (value) => {
      setWanted(value);
      schedule();
    },
    // A double-click on the thumb: back to the default size.
    onReset: () => {
      setWanted(ORGANISE_THUMB_SIZE.initial);
      schedule();
      save(clamp(wanted));
    },
    onTick: () => {},
  });
  input.addEventListener("change", () => save(clamp(Number(input.value))));

  return {
    // The stored size and its limits (the reader's preferences), drawn at
    // once: Organise is opening, there is no place to keep yet.
    restore(size, min = limits.min, max = limits.max) {
      limits = { min, max };
      input.min = String(min);
      input.max = String(max);
      setWanted(clamp(Number.isFinite(size) ? size : ORGANISE_THUMB_SIZE.initial));
      draw(wanted);
      showOnSlider();
    },
    // Ctrl + mouse wheel (and a touchpad pinch) over the grid.
    wheel(deltaY) {
      wheelDelta += deltaY;
      schedule();
      saveSoon();
    },
    size: () => shown,
    // The limits the preferences gave (organise.js draws every thumbnail
    // for the largest).
    limits: () => ({ ...limits }),
  };
}
