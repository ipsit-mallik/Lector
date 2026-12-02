// Organise pages' grid (docs/DESIGN_SYSTEM.md § "Organise pages"): one cell
// per page of the draft, the selection, keyboard focus and dragging. It draws
// what organise.js hands it, which is the page's own prediction of the draft
// (organise-plan.js) the moment an action is taken, and Python's draft when
// the two differ; it reports what the reader did.
//
// Cells are options (role "option") in a multi-select listbox, with one tab
// stop that the arrow keys move (roving focus). Each holds a few mouse
// controls of its own, shown on hover (organise.css): a check that adds the
// page to the selection or takes it out, a mini bar that rotates or deletes
// that page alone, and a "+" in the gap before it (and after the last page)
// that opens Insert pages at that gap. They take no keyboard focus and are
// hidden from assistive technology: the toolbar does the same for the
// keyboard and for a screen reader. Each cell belongs to a page
// (its key: the source page), never to a position, so a change reorders the
// cells already there: no cell or image is made again for a move, and
// thumbnails (organise-thumbs.js) are never fetched again for one. Changes
// are animated by organise-motion.js; mouse dragging is organise-drag.js.
"use strict";

function createOrganiseGrid({
  grid, scroller, insertionBar, thumbnail, onMove, onSelectionChange, onDelete,
  onPageAction = () => {}, onInsertAt = () => {},
  onRendered = () => {}, onSettled = () => {},
}) {
  let pages = [];
  let positions = new Map(); // key -> position
  let selected = new Set(); // keys
  let anchorKey = null;
  let focusKey = null;
  // key -> the page number it had when Organise opened, for the document's
  // own pages that were moved ("· was 4"); `lastMoved` are the pages of the
  // move that made the order shown, which are the ones labelled when either
  // of two could be. `moveOfOrder` remembers that move for each order a move
  // made, so an Undo or Redo back to an order labels the pages its own move
  // did, not those of the move just taken back.
  let movedFrom = new Map();
  let lastMoved = new Set();
  let moveOfOrder = new Map();

  // The order of the document's own pages, which only a move changes (an
  // insert adds other pages, a rotate turns, a delete leaves an order no
  // move made).
  function docOrder(list) {
    return list.filter((page) => page.source === ORGANISE_DOC_SOURCE).map((page) => page.key).join(",");
  }

  const cellsByKey = new Map();
  // Cells of pages taken out of the draft, kept so that an Undo brings back
  // the same cell, image and all.
  const retired = new Map();
  const motion = createOrganiseMotion({ grid, scroller, onSettled });
  const thumbs = createOrganiseThumbs({
    scroller,
    thumbnail,
    pageOf: (cell) => pages[positions.get(cell.dataset.key)] || null,
    cellOf: (key) => cellsByKey.get(key) || null,
    turnMs: motion.turnMs,
  });

  function positionOf(key) {
    return positions.has(key) ? positions.get(key) : -1;
  }

  function selectedPositions() {
    return pages.map((page, i) => (selected.has(page.key) ? i : -1)).filter((i) => i >= 0);
  }

  // The cells of the draft, in order (not the ones fading out of it).
  function liveCells() {
    return pages.map((page) => cellsByKey.get(page.key));
  }

  // ---- Cells ----------------------------------------------------------------

  function cellLabel(page, position) {
    const parts = [`Page ${position + 1}`];
    if (page.new) parts.push("new");
    if (movedFrom.has(page.key)) parts.push(`was page ${movedFrom.get(page.key)}`);
    if (page.turn) parts.push(`rotated ${page.turn}°`);
    if (selected.has(page.key)) parts.push("selected");
    return parts.join(", ");
  }

  function span(className, { icon, text } = {}) {
    const el = document.createElement("span");
    el.className = className;
    if (icon) el.dataset.icon = icon;
    if (text) el.textContent = text;
    return el;
  }

  // One of a cell's mouse controls: no tab stop, and no click on it reaches
  // the cell (a press on it starts no drag either: `cellAt`).
  function control(tag, className, name, { icon, title } = {}) {
    const el = document.createElement(tag);
    el.className = className;
    el.dataset.control = name;
    el.tabIndex = -1;
    el.setAttribute("aria-hidden", "true");
    if (tag === "button") el.type = "button";
    if (icon) el.dataset.icon = icon;
    if (title) el.title = title;
    // A press keeps the keyboard focus where it was (on the page).
    el.addEventListener("mousedown", (ev) => ev.preventDefault());
    return el;
  }

  function miniButton(name, icon, title, extra = "") {
    return control("button", `icon-btn icon-btn--sm organise-mini-btn ${extra}`.trim(), name, { icon, title });
  }

  // A cell: the page in its box (with the mini bar over its foot and the
  // check at its top-left corner, organise-thumbs.js's placeCheck), its
  // number (and "· was N" once moved), the "New" pill, and the "+" for the
  // gap before it; the last page shows one after it as well.
  function buildCell(page) {
    const cell = document.createElement("div");
    cell.className = "organise-page";
    cell.setAttribute("role", "option");
    cell.dataset.key = page.key;
    const img = document.createElement("img");
    img.alt = "";
    img.draggable = false;
    img.hidden = true;
    // Decoded off the main thread: a page arriving never holds up a frame.
    img.decoding = "async";
    const paper = span("organise-paper");
    paper.appendChild(img);
    const mini = span("organise-minibar");
    mini.append(
      miniButton("rotate-left", "rotate_left", "Rotate left"),
      miniButton("rotate-right", "rotate_right", "Rotate right"),
      miniButton("delete", "remove", "Delete", "organise-mini-btn--danger"),
    );
    const box = span("organise-thumb-box");
    const label = span("organise-page-label");
    const num = span("organise-page-num");
    const was = span("organise-was");
    was.hidden = true;
    label.append(num, was);
    const check = control("span", "organise-check", "check", { icon: "check" });
    const pill = span("organise-new", { text: "New" });
    pill.setAttribute("aria-hidden", "true");
    const before = control("button", "organise-gap-add", "insert-before", { title: "Insert pages here" });
    const after = control("button", "organise-gap-add organise-gap-add--end", "insert-end", { title: "Insert pages at the end" });
    for (const plus of [before, after]) plus.appendChild(span("organise-gap-plus", { icon: "plus" }));
    box.append(paper, mini, before, after, check);
    cell.append(box, label, pill);
    cell.paper = paper;
    cell.check = check;
    cell.img = img;
    cell.num = num;
    cell.was = was;
    cell.thumbState = thumbs.newState();
    mountIcons(cell);
    cell.addEventListener("click", (ev) => {
      const used = controlOf(ev.target, cell);
      if (!used) {
        clickCell(ev, cell.dataset.key);
        return;
      }
      ev.stopPropagation();
      useControl(used.dataset.control, cell.dataset.key);
    });
    return cell;
  }

  // The control `target` is in, inside `cell`, if any.
  function controlOf(target, cell) {
    for (let n = target; n && n !== cell; n = n.parentNode) {
      if (n.dataset && n.dataset.control) return n;
    }
    return null;
  }

  function useControl(name, key) {
    const position = positionOf(key);
    if (position < 0) return; // a deleted page, fading out
    if (name === "check") togglePage(key);
    else if (name === "insert-before") onInsertAt(position);
    else if (name === "insert-end") onInsertAt(pages.length);
    else onPageAction(name, position);
  }

  // A cell drawn as `page` at `position`. One whose number, selection, focus,
  // turn and labels are as last drawn is left alone: a move touches the few
  // cells it moved, not all of them (a long document has hundreds).
  function updateCell(cell, page, position) {
    const on = selected.has(page.key);
    const was = movedFrom.get(page.key) || 0;
    const last = position === pages.length - 1;
    const drawn = `${position}|${on}|${page.key === focusKey}|${page.turn}|${Boolean(page.new)}|${was}|${last}`;
    if (cell.drawn === drawn) return;
    cell.drawn = drawn;
    cell.dataset.position = String(position);
    cell.setAttribute("aria-selected", String(on));
    cell.setAttribute("aria-label", cellLabel(page, position));
    cell.classList.toggle("is-selected", on);
    cell.classList.toggle("is-new", Boolean(page.new));
    cell.classList.toggle("is-last", last);
    cell.tabIndex = page.key === focusKey ? 0 : -1;
    cell.num.textContent = String(position + 1);
    cell.was.textContent = was ? `· was ${was}` : "";
    cell.was.hidden = !was;
    thumbs.paint(cell, page);
  }

  // The grid's children made `order` (with the cells fading out kept where
  // they are), moving as few cells as it simply can: walking back from the
  // end, a cell is moved only when the one after it isn't already right.
  function arrange(order, leaving) {
    const rest = [...order];
    const wanted = [];
    for (const child of [...grid.children]) {
      if (leaving.has(child)) wanted.push(child);
      else if (rest.length) wanted.push(rest.shift());
    }
    wanted.push(...rest);
    let next = null;
    for (let i = wanted.length - 1; i >= 0; i -= 1) {
      const cell = wanted[i];
      if (cell.parentNode !== grid || cell.nextElementSibling !== next) grid.insertBefore(cell, next);
      next = cell;
    }
  }

  // Cells of pages no longer in the draft: out of the grid's bookkeeping at
  // once (so nothing can select, focus or drop on them), still on screen
  // while they fade.
  function retire(cell) {
    cellsByKey.delete(cell.dataset.key);
    retired.set(cell.dataset.key, cell);
    thumbs.forget(cell);
    cell.classList.add("is-leaving");
    cell.setAttribute("aria-hidden", "true");
    cell.tabIndex = -1;
  }

  // A page back in the draft: its old cell if there is one, else a new one.
  function cellFor(page) {
    const kept = retired.get(page.key);
    if (!kept) return buildCell(page);
    retired.delete(page.key);
    kept.classList.remove("is-leaving");
    kept.removeAttribute("aria-hidden");
    return kept;
  }

  // Draws `next` (a plan: the page's prediction or Python's draft), keeping
  // each page's cell. `selection` is the positions to select now, `focus`
  // the position to move focus to; `lead` the positions whose pages were
  // moved (they land first); `rotated` the positions just turned by Rotate,
  // whose image at the new turn is fetched in the background.
  function render(next, { selection, focus, lead = [], rotated = [] } = {}) {
    motion.finish();
    const animate = pages.length > 0; // opening draws the grid without motion
    const hadFocus = grid.contains(document.activeElement);
    const first = animate ? motion.snapshot(liveCells()) : new Map();
    pages = next;
    positions = new Map(pages.map((page, i) => [page.key, i]));
    const docKeys = docOrder(pages);
    if (lead.length) {
      lastMoved = new Set(lead.map((i) => pages[i] && pages[i].key).filter(Boolean));
      moveOfOrder.set(docKeys, lastMoved);
    } else if (moveOfOrder.has(docKeys)) {
      lastMoved = moveOfOrder.get(docKeys);
    }
    movedFrom = OrganisePlan.movedOriginals(pages, lastMoved);
    if (selection) selected = new Set(selection.map((i) => pages[i] && pages[i].key).filter(Boolean));
    selected = new Set([...selected].filter((key) => positions.has(key)));
    if (!positions.has(anchorKey)) anchorKey = null;
    if (typeof focus === "number" && pages[focus]) focusKey = pages[focus].key;
    if (!positions.has(focusKey)) {
      const firstSelected = selectedPositions()[0];
      focusKey = pages.length ? pages[firstSelected ?? 0].key : null;
    }
    const gone = [...cellsByKey.values()].filter((cell) => !positions.has(cell.dataset.key));
    gone.forEach(retire);
    const entering = new Set();
    const order = pages.map((page, position) => {
      let cell = cellsByKey.get(page.key);
      if (!cell) {
        cell = cellFor(page);
        cellsByKey.set(page.key, cell);
        entering.add(cell);
      }
      updateCell(cell, page, position);
      return cell;
    });
    arrange(order, new Set(gone));
    for (const cell of entering) thumbs.observe(cell);
    for (const position of rotated) {
      const page = pages[position];
      if (page) thumbs.fetchTurned(cellsByKey.get(page.key), page);
    }
    if (hadFocus || typeof focus === "number") focusCell(focusKey, { scroll: typeof focus === "number" });
    if (animate) {
      const leadCells = new Set(lead.map((i) => pages[i] && cellsByKey.get(pages[i].key)).filter(Boolean));
      motion.slide(first, order, { lead: leadCells, entering });
    }
    if (gone.length) {
      motion.leave(gone, (slide) => {
        const before = slide ? motion.snapshot(liveCells()) : null;
        for (const cell of gone) cell.remove();
        if (before) motion.slide(before, liveCells());
      });
    }
    drag.refresh();
    onRendered();
    onSelectionChange();
  }

  function refreshSelection() {
    pages.forEach((page, position) => {
      const cell = cellsByKey.get(page.key);
      if (cell) updateCell(cell, page, position);
    });
    onSelectionChange();
  }

  function setSelection(keys, { anchor = anchorKey, focus = focusKey } = {}) {
    selected = new Set(keys);
    anchorKey = anchor;
    focusKey = focus;
    refreshSelection();
  }

  // The check on a page: in or out of the selection, the rest as it is.
  function togglePage(key) {
    const next = new Set(selected);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    setSelection(next, { anchor: key, focus: key });
    focusCell(key, { scroll: false });
  }

  function rangeKeys(fromKey, toKey) {
    const a = positionOf(fromKey);
    const b = positionOf(toKey);
    if (a < 0 || b < 0) return [toKey];
    const [lo, hi] = a <= b ? [a, b] : [b, a];
    return pages.slice(lo, hi + 1).map((page) => page.key);
  }

  function clickCell(ev, key) {
    if (!positions.has(key)) return; // a deleted page, fading out
    if (ev.shiftKey && anchorKey) {
      setSelection(rangeKeys(anchorKey, key), { focus: key });
    } else if (ev.ctrlKey || ev.metaKey) {
      const next = new Set(selected);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      setSelection(next, { anchor: key, focus: key });
    } else {
      setSelection([key], { anchor: key, focus: key });
    }
    focusCell(key);
  }

  function focusCell(key, { scroll = true } = {}) {
    const cell = cellsByKey.get(key);
    if (!cell) return;
    focusKey = key;
    for (const other of cellsByKey.values()) other.tabIndex = other === cell ? 0 : -1;
    cell.focus({ preventScroll: true });
    if (scroll) cell.scrollIntoView({ block: "nearest" });
  }

  // A press on the grid's own background (not on a page) clears the selection.
  for (const background of [grid, scroller]) {
    background.addEventListener("click", (ev) => {
      if (ev.target === background) setSelection([], { anchor: null });
    });
  }

  // ---- Thumbnail size (organise-size.js) -----------------------------------

  // The cell to keep in place while the thumbnail size changes: the focused
  // page when it is selected and on screen, else the first selected page on
  // screen, else the first page on screen.
  function anchorCell() {
    if (!pages.length) return null;
    const view = scroller.getBoundingClientRect();
    const onScreen = (cell) => {
      const r = cell.getBoundingClientRect();
      return r.bottom > view.top && r.top < view.bottom;
    };
    const focused = cellsByKey.get(focusKey);
    if (focused && selected.has(focusKey) && onScreen(focused)) return focused;
    for (const page of pages) {
      if (!selected.has(page.key)) continue;
      const cell = cellsByKey.get(page.key);
      if (cell && onScreen(cell)) return cell;
    }
    return firstOnScreen(view);
  }

  // The first cell whose bottom is below the scroller's top. Cells are in
  // reading order, so their bottoms never go back up: a binary search, a
  // handful of reads however long the document.
  function firstOnScreen(view) {
    const cells = liveCells();
    let lo = 0;
    let hi = cells.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (cells[mid].getBoundingClientRect().bottom > view.top) hi = mid;
      else lo = mid + 1;
    }
    return cells[lo] || null;
  }

  // ---- Keyboard -------------------------------------------------------------

  function columns() {
    const cells = liveCells();
    if (!cells.length) return 1;
    const top = cells[0].offsetTop;
    let count = 0;
    while (count < cells.length && cells[count].offsetTop === top) count += 1;
    return Math.max(1, count);
  }

  const STEP_KEYS = { ArrowLeft: -1, ArrowRight: 1 };

  function toggleFocused() {
    const next = new Set(selected);
    if (next.has(focusKey)) next.delete(focusKey);
    else next.add(focusKey);
    setSelection(next, { anchor: focusKey });
  }

  // The grid's own keys; true when the key was one of them.
  function handleKey(ev) {
    if (!pages.length) return false;
    const ctrl = ev.ctrlKey || ev.metaKey;
    if (ctrl && ev.key in STEP_KEYS) {
      const chosen = selectedPositions();
      if (chosen.length) onMove({ kind: "shift", positions: chosen, step: STEP_KEYS[ev.key], at: ev.timeStamp });
      return true;
    }
    const at = Math.max(0, positionOf(focusKey));
    let target = null;
    if (ev.key in STEP_KEYS) target = at + STEP_KEYS[ev.key];
    else if (ev.key === "ArrowUp") target = at - columns();
    else if (ev.key === "ArrowDown") target = at + columns();
    else if (ev.key === "Home") target = 0;
    else if (ev.key === "End") target = pages.length - 1;
    if (target !== null && !ctrl) {
      const key = pages[Math.min(Math.max(target, 0), pages.length - 1)].key;
      if (ev.shiftKey) {
        const anchor = anchorKey || focusKey;
        setSelection(rangeKeys(anchor, key), { anchor, focus: key });
      }
      focusCell(key);
      return true;
    }
    if (ev.key === " " && !ctrl) {
      toggleFocused();
      return true;
    }
    // Enter selects the focused page alone, as a click does (what a cell did
    // as a button, before it held buttons of its own).
    // Only from a page: Enter on a toolbar button still presses it.
    const onPage = Boolean(ev.target) && ev.target.parentNode === grid;
    if (ev.key === "Enter" && onPage && !ctrl && !ev.shiftKey && focusKey) {
      setSelection([focusKey], { anchor: focusKey, focus: focusKey });
      return true;
    }
    if (ev.key === "Delete" && !ctrl) {
      onDelete();
      return true;
    }
    return false;
  }

  // Keyboard or pointer, whichever was used last: with the keyboard, the
  // focused page shows its ring and looks as a hovered one does
  // (organise.css). A modifier alone (Ctrl held for Ctrl+click) is neither.
  const MODIFIER_KEYS = new Set(["Control", "Shift", "Alt", "Meta"]);
  document.addEventListener("keydown", (ev) => {
    if (!MODIFIER_KEYS.has(ev.key)) grid.classList.add("is-keyboard");
  }, true);
  document.addEventListener("pointerdown", () => grid.classList.remove("is-keyboard"), true);

  grid.addEventListener("keydown", (ev) => {
    if (handleKey(ev)) {
      ev.preventDefault();
      ev.stopPropagation();
    }
  });

  // ---- Dragging (organise-drag.js) ---------------------------------------

  // The live cell `target` is in, if any (not one fading out); none for a
  // press on one of a cell's controls, which is a click, never a drag.
  function cellAt(target) {
    for (let n = target; n && n !== grid; n = n.parentNode) {
      if (n.dataset && n.dataset.control) return null;
      if (n.parentNode === grid) return positions.has(n.dataset.key) ? n : null;
    }
    return null;
  }

  // A drag picks up the selection, in its order; a page pressed outside it
  // is selected alone first. Where the cells are drawn is where they are:
  // no motion is left running under a drag.
  function pickUp(key) {
    if (!positions.has(key)) return [];
    motion.finish();
    if (!selected.has(key)) setSelection([key], { anchor: key, focus: key });
    return pages.filter((page) => selected.has(page.key)).map((page) => page.key);
  }

  // Dropped in `gap`: a move, unless onto the block's own place.
  function dropKeys(keys, gap, at) {
    const moved = keys.map(positionOf).filter((i) => i >= 0).sort((a, b) => a - b);
    if (!moved.length) return;
    const lo = moved[0];
    const hi = moved[moved.length - 1];
    if (hi - lo + 1 === moved.length && gap >= lo && gap <= hi + 1) return;
    onMove({ kind: "move", positions: moved, gap, at });
  }

  const drag = createOrganiseDrag({
    grid, scroller, insertionBar, motion, liveCells, cellAt, pickUp, drop: dropKeys,
  });

  return {
    render,
    selectedPositions,
    selectAll: () => setSelection(pages.map((page) => page.key)),
    selectNone: () => setSelection([], { anchor: null }),
    allSelected: () => pages.length > 0 && selected.size === pages.length,
    pageCount: () => pages.length,
    focusPosition: (position) => pages[position] && focusCell(pages[position].key),
    // What the delete confirmation shows of a page: its thumbnail if drawn
    // (`src`, `width`, `height`, or null), the turn it is shown at and its
    // number.
    pageView: (position) => {
      const page = pages[position];
      if (!page) return null;
      return { ...thumbs.view(cellsByKey.get(page.key), page), number: position + 1 };
    },
    // Back to the page that had focus (after a dialog over the grid closes).
    focusCurrent: () => focusKey && focusCell(focusKey, { scroll: false }),
    // Done has started: no new thumbnail requests from here on.
    freeze: thumbs.freeze,
    // Done failed and the grid stays: thumbnails load again.
    thaw: thumbs.thaw,
    handleKey,
    // A drag under way ends with nothing changed (Organise is closing).
    cancelDrag: () => drag.cancel(),
    // The thumbnail size (organise-size.js): what to keep in place, and the
    // cells' new rectangles for a drag under way.
    anchorCell,
    resized: () => drag.refresh(),
    // Organise is opening on a new draft: no move of an earlier one counts.
    forgetMoves: () => {
      lastMoved = new Set();
      moveOfOrder = new Map();
    },
  };
}
