// Organise pages (docs/PRD.md § "Post-v1: file tools" → Tier 2): rotate,
// delete, reorder, extract and insert pages, in a grid that replaces the
// reader's chrome while it is open (docs/DESIGN_SYSTEM.md § "Organise pages").
//
// Everything here edits a draft held in Python (Api.organise_*, reading/
// page_plan.py), never the document: Done applies it as one undoable change
// ("Page changes"), through page-change-busy.js. The grid itself is
// organise-grid.js; the reader (reading-save.js) opens this view and asks it, before the reader
// is left or the window closes, to apply what is pending.
//
// Optimistic (docs/ARCHITECTURE.md § "Optimistic Organise"): an action shows
// in the frame of its input, from the page's own copy of the draft
// (organise-plan.js), and is then sent to Python, one at a time in the order
// taken. When Python's answer is the same draft nothing more happens; when it
// refuses or differs, the grid goes to Python's draft and a toast says what
// couldn't be done, and actions queued behind it are dropped (they were
// predicted from the draft that didn't happen).
"use strict";

const ORGANISE_HINT = "Drag to reorder · Ctrl+click adds to selection · Ctrl+A selects all";
const ORGANISE_NEEDS_SELECTION = "Select pages first";
// How long a toast with a file's buttons (Open, Show in folder) stays up.
const ORGANISE_FILE_TOAST_MS = 8000;
// Applying failed in a way Python couldn't put in words (the bridge itself).
const ORGANISE_APPLY_FAILED = "Couldn't apply the page changes. The PDF is as it was; your changes are still here.";
const ORGANISE_REASONS = {
  every_page: "A PDF needs at least one page. Keep one or use Extract instead.",
};
// What a refused or different answer says, by action.
const ORGANISE_VERBS = { move: "move", shift: "move", rotate: "rotate", delete: "delete", insert: "insert" };

const organiseView = document.getElementById("organiseView");
const organiseDocName = document.getElementById("organiseDocName");
const organiseUndoBtn = document.getElementById("organiseUndoBtn");
const organiseRedoBtn = document.getElementById("organiseRedoBtn");
const organiseDoneBtn = document.getElementById("organiseDoneBtn");
const organiseCancelBtn = document.getElementById("organiseCancelBtn");
const organiseDeleteBtn = document.getElementById("organiseDeleteBtn");
const organiseSelectionText = document.getElementById("organiseSelectionText");
const organiseSelectAll = document.getElementById("organiseSelectAll");
const organiseUnsavedDot = document.getElementById("organiseUnsavedDot");
const organiseCount = document.getElementById("organiseCount");
const organiseNeedsSelection = [...organiseView.querySelectorAll("[data-needs-selection]")];

let organiseHooks = {
  title: () => "",
  onOpen: () => {},
  onClose: () => {},
  // Opens a PDF a file job wrote (Extract's Open), as the reader does.
  openOutput: () => {},
  // Organise started from Home: Cancel goes back there instead of to
  // reading (reading-save.js's leaveOrganiseForHome). Done always stays in
  // the reader, which then forgets the way back (`stayInReader`).
  returnsHome: () => false,
  leaveForHome: () => {},
  stayInReader: () => {},
  // Resolves once the reader behind is drawn and ready to be shown: opened
  // from Home, it isn't drawn until Organise is left for it.
  readyReader: async () => {},
};
let organiseOpen = false;
// The draft as this page has it (OrganisePlan.history): Python's, plus the
// actions taken since that Python hasn't answered yet.
let organiseHistory = OrganisePlan.history({ pages: [], steps: 0, can_redo: false });
let organiseActionToast = null;
// Steps to Python, one at a time, in order. A resync (or leaving) starts a
// new epoch, and the steps of an older one are not sent.
let organiseQueue = Promise.resolve();
let organiseEpoch = 0;

function configureOrganise(hooks) {
  organiseHooks = { ...organiseHooks, ...hooks };
}

function isOrganiseOpen() {
  return organiseOpen;
}

// Sent here from Home to organise (reading.js, from the first frame): the
// view is shown at once, with a placeholder tile per page (the page's
// number, its paper as a skeleton), until `openOrganise` has the draft and
// draws the real ones in their place. `pages` and `name` come with Home's
// note. Only the first screenful or so is drawn.
const ORGANISE_PLACEHOLDER_MAX_TILES = 48;

function showOrganisePlaceholder({ pages = 0, name = "" } = {}) {
  const grid = document.getElementById("organiseGrid");
  organiseView.hidden = false;
  document.querySelector(".reading-view").classList.add("is-organising");
  organiseDocName.textContent = name || "";
  const tiles = [];
  for (let n = 0; n < Math.min(pages, ORGANISE_PLACEHOLDER_MAX_TILES); n++) {
    const cell = document.createElement("span");
    cell.className = "organise-page organise-page--placeholder";
    cell.setAttribute("aria-hidden", "true");
    const box = document.createElement("span");
    box.className = "organise-thumb-box";
    const paper = document.createElement("span");
    paper.className = "organise-paper skeleton";
    box.appendChild(paper);
    const num = document.createElement("span");
    num.className = "organise-page-num";
    num.textContent = String(n + 1);
    cell.append(box, num);
    tiles.push(cell);
  }
  grid.replaceChildren(...tiles);
  grid.dataset.placeholder = "true";
}

// The placeholder tiles go, leaving the grid to organise-grid.js; with
// `hide`, the view too (Organise couldn't open after all).
function clearOrganisePlaceholder({ hide = false } = {}) {
  const grid = document.getElementById("organiseGrid");
  document.documentElement.classList.remove("organise-pending");
  if (grid.dataset.placeholder !== "true") return;
  delete grid.dataset.placeholder;
  grid.replaceChildren();
  if (hide) {
    organiseView.hidden = true;
    document.querySelector(".reading-view").classList.remove("is-organising");
  }
}

// Each thumbnail is drawn once, its longer side as tall as the largest
// thumbnail's box on this screen; every smaller size is that image scaled
// down by CSS (organise-size.js). The largest is what the preferences gave
// (settings.ORGANISE_THUMB_SIZE_MAX), so the images follow it if it changes.
function organiseThumbLongEdge() {
  return Math.round(organiseSize.limits().max * ORGANISE_BOX_RATIO * (window.devicePixelRatio || 1));
}

const organiseGrid = createOrganiseGrid({
  grid: document.getElementById("organiseGrid"),
  scroller: document.getElementById("organiseScroll"),
  insertionBar: document.getElementById("organiseInsertion"),
  thumbnail: (page, turn) => {
    const painted = OrganiseTiming.thumbRequested();
    return callApi("organise_thumbnail", page.source, page.index, organiseThumbLongEdge(), turn)
      .finally(painted);
  },
  onMove: ({ kind, at, ...args }) => {
    OrganiseTiming.input(kind, args.positions.length, at);
    organiseAct(kind, args);
  },
  onSelectionChange: () => updateOrganiseChrome(),
  onDelete: () => organiseDelete(),
  // A page's own mini bar: that page alone, the selection left as it is.
  onPageAction: (action, position) => organisePageAction(action, position),
  // The "+" between pages: Insert pages with that gap already chosen.
  onInsertAt: (gap) => organiseInsert({ gap }),
  onRendered: () => {
    OrganiseTiming.mark("render");
    OrganiseTiming.changed();
  },
  onSettled: () => OrganiseTiming.mark("settled"),
});

const organiseSize = createOrganiseSize({
  grid: document.getElementById("organiseGrid"),
  scroller: document.getElementById("organiseScroll"),
  input: document.getElementById("organiseThumbSize"),
  anchor: () => organiseGrid.anchorCell(),
  onResized: () => organiseGrid.resized(),
  save: (size) => {
    callApi("set_organise_thumb_size", size).catch((err) => console.error("organise: storing the thumbnail size", err));
  },
});

// Ctrl + mouse wheel while Organise is open (reading-zoom.js sends it here
// rather than to the reader's zoom): over the grid it sizes the thumbnails;
// anywhere else in the view it does nothing.
function organiseWheelSize(ev) {
  const scroller = document.getElementById("organiseScroll");
  if (scroller.contains(ev.target)) organiseSize.wheel(ev.deltaY);
}

function organisePlural(count, one, many) {
  return `${count} ${count === 1 ? one : many}`;
}

// The toolbar's states (Select all and its count, the buttons that need a
// selection, Undo and Redo), the header's unsaved dot and the footer's count.
function updateOrganiseChrome() {
  const total = organiseGrid.pageCount();
  const chosen = organiseGrid.selectedPositions().length;
  organiseSelectionText.textContent = chosen ? `${chosen} of ${total} selected` : "Select all";
  organiseSelectAll.checked = organiseGrid.allSelected();
  for (const button of organiseNeedsSelection) {
    button.setAttribute("aria-disabled", String(!chosen));
    button.title = chosen ? button.dataset.title || "" : ORGANISE_NEEDS_SELECTION;
  }
  const counts = OrganisePlan.counts(organiseHistory);
  setOrganiseHistoryButton(organiseUndoBtn, counts.can_undo, "Undo  (Ctrl+Z)", "Nothing to undo");
  setOrganiseHistoryButton(organiseRedoBtn, counts.can_redo, "Redo  (Ctrl+Y)", "Nothing to redo");
  const changes = counts.steps;
  const changesText = changes ? organisePlural(changes, "unsaved change", "unsaved changes") : "no changes";
  organiseCount.textContent = `${organisePlural(total, "page", "pages")} · ${changesText}`;
  // The reader's dot (reading-chrome.js), here for the draft as well: shown
  // while the draft has changes, or the document already had unsaved ones.
  const docDirty = typeof state === "object" && state !== null && Boolean(state.is_dirty);
  const unsaved = changes > 0 || docDirty;
  organiseUnsavedDot.classList.toggle("is-shown", unsaved);
  organiseUnsavedDot.setAttribute("aria-hidden", String(!unsaved));
  if (unsaved) organiseUnsavedDot.dataset.tooltip = "Unsaved changes";
  else delete organiseUnsavedDot.dataset.tooltip;
}

function setOrganiseHistoryButton(button, enabled, title, emptyTitle) {
  button.setAttribute("aria-disabled", String(!enabled));
  button.title = enabled ? title : emptyTitle;
}

// Takes Python's draft as it is (opening, and after a step that went
// differently than predicted).
function showOrganiseDraft(view, { selection } = {}) {
  organiseHistory = OrganisePlan.history(view);
  organiseGrid.render(view.pages, { selection });
  updateOrganiseChrome();
}

function organiseSteps() {
  return OrganisePlan.counts(organiseHistory).steps;
}

// Opens the view, focused on the page being read. False, with a toast saying
// why, for a PDF whose pages can't be changed.
async function openOrganise() {
  if (organiseOpen || isPageChangeBusy()) {
    clearOrganisePlaceholder({ hide: !organiseOpen });
    return false;
  }
  const [view, prefs] = await Promise.all([
    callApi("organise_begin"),
    callApi("get_reading_preferences").catch(() => null),
  ]);
  if (!view.ok) {
    clearOrganisePlaceholder({ hide: true });
    showToast(view.message);
    return false;
  }
  clearOrganisePlaceholder();
  organiseOpen = true;
  OrganiseTiming.enable(view.debug);
  // Its own grammar ("done", "cancel"), the globals still heard.
  callApi("set_voice_context", "organise");
  organiseDocName.textContent = organiseHooks.title();
  organiseHooks.onOpen();
  organiseView.hidden = false;
  document.querySelector(".reading-view").classList.add("is-organising");
  organiseCount.hidden = false;
  if (prefs && Number.isFinite(prefs.organise_thumb_size)) {
    organiseSize.restore(prefs.organise_thumb_size, prefs.organise_thumb_size_min, prefs.organise_thumb_size_max);
  }
  organiseGrid.forgetMoves();
  showOrganiseDraft(view);
  organiseGrid.focusPosition(Math.min(view.page_index || 0, view.pages.length - 1));
  return true;
}

// `keepOnScreen`: Organise is over, but its view stays up until the page is
// replaced (Cancel going back to Home), so nothing else shows in between.
function closeOrganiseView({ keepOnScreen = false } = {}) {
  organiseGrid.cancelDrag();
  organiseOpen = false;
  organiseEpoch += 1;
  if (organiseActionToast) organiseActionToast();
  if (keepOnScreen) return;
  callApi("set_voice_context", "reading");
  organiseView.hidden = true;
  organiseCount.hidden = true;
  document.querySelector(".reading-view").classList.remove("is-organising");
  organiseHooks.onClose();
}

// One action on the draft: `rotate`, `move`, `shift`, `insert` (with the
// file's page `count`) or `delete` (from its confirmation). Shown at once,
// from the page's own copy of the draft, then sent to Python. Returns `{ok,
// changed, selection}`; a refusal the page can already see says why and
// sends nothing. A move offers Undo. With `keepSelection` (a page's own mini
// bar) the selection stays as it was rather than becoming the pages acted on.
function organiseAct(kind, args, { keepSelection = false } = {}) {
  if (!organiseOpen || isPageChangeBusy()) return null;
  let predicted;
  try {
    predicted = OrganisePlan.apply(OrganisePlan.current(organiseHistory), kind, args);
  } catch (err) {
    if (!(err instanceof OrganisePlanError)) throw err;
    const reason = ORGANISE_REASONS[err.reason];
    if (reason) showToast(reason);
    return { ok: false, reason: err.reason };
  }
  const { history, changed } = OrganisePlan.push(organiseHistory, predicted.plan);
  organiseHistory = history;
  const { selection } = predicted;
  const moving = kind === "move" || kind === "shift";
  organiseGrid.render(predicted.plan, {
    selection: keepSelection ? undefined : selection,
    focus: !keepSelection && selection.length ? selection[0] : undefined,
    lead: moving ? selection : [],
    rotated: kind === "rotate" ? selection : [],
  });
  updateOrganiseChrome();
  const { count, ...sent } = args;
  const pages = args.positions ? args.positions.length : count;
  queueOrganiseStep({ kind, call: ["organise_action", kind, sent], expected: predicted.plan, pages });
  if (changed && moving) showOrganiseUndoToast(`Moved ${organisePlural(pages, "page", "pages")}`);
  return { ok: true, changed, selection };
}

// Sends one step to Python behind those already queued. `expected` is the
// plan the page has shown for it (null when it couldn't predict one: an
// Undo or Redo past what it has seen, which then shows Python's answer).
function queueOrganiseStep({ kind, call, expected, pages }) {
  const epoch = organiseEpoch;
  const counts = OrganisePlan.counts(organiseHistory);
  const run = OrganiseTiming.current();
  organiseQueue = organiseQueue.then(async () => {
    if (epoch !== organiseEpoch || !organiseOpen) return;
    OrganiseTiming.mark("bridge", run);
    let reply = null;
    try {
      reply = await callApi(...call);
    } catch (err) {
      console.error("organise: a step failed", err);
    }
    OrganiseTiming.mark("python", run);
    if (epoch !== organiseEpoch || !organiseOpen) return;
    if (expected === null && reply && reply.ok) {
      showOrganiseDraft(reply);
      return;
    }
    if (reply && reply.ok && organiseAgrees(reply, expected, counts)) return;
    await resyncOrganise(kind, pages, reply);
  });
}

function organiseAgrees(reply, expected, counts) {
  return OrganisePlan.samePlan(reply.pages, expected) && reply.steps === counts.steps
    && reply.can_undo === counts.can_undo && reply.can_redo === counts.can_redo;
}

// Python refused a step, or did something else: the grid goes to Python's
// draft (moving there as any change does), and the steps queued behind it
// are dropped.
async function resyncOrganise(kind, pages, reply) {
  organiseEpoch += 1;
  let view = reply && Array.isArray(reply.pages) ? reply : null;
  if (!view) {
    try {
      view = await callApi("organise_begin");
    } catch (err) {
      console.error("organise: reading the draft failed", err);
    }
  }
  if (!organiseOpen) return;
  if (view && Array.isArray(view.pages)) {
    showOrganiseDraft(view, { selection: view.ok ? view.selection : undefined });
    keepOrganiseFocus();
  }
  showOrganiseToast(organiseFailedText(kind, pages));
}

function organiseFailedText(kind, pages) {
  if (kind === "undo" || kind === "redo") return `Couldn't ${kind} that change`;
  return `Couldn't ${ORGANISE_VERBS[kind] || "change"} ${pages === 1 ? "that page" : "those pages"}`;
}

// Resolves once Python has every step taken so far (Done, Extract and
// leaving read Python's draft, so they wait for it).
async function organiseSettled() {
  let seen;
  do {
    seen = organiseQueue;
    await seen;
  } while (seen !== organiseQueue);
}

function showOrganiseUndoToast(text) {
  showOrganiseToast(text, { actionLabel: "Undo", onAction: () => organiseUndo() });
}

// One toast of Organise's at a time: a new one takes the last one's place.
function showOrganiseToast(text, options) {
  if (organiseActionToast) organiseActionToast();
  organiseActionToast = showToast(text, options);
}

// Voice (Milestone F2.10). A spoken Rotate or Delete with nothing selected
// says why, where the buttons it stands for are dimmed with that tooltip.
function organiseVoiceOnSelection(action) {
  if (!organiseOpen) return;
  if (!organiseGrid.selectedPositions().length) {
    showToast(ORGANISE_NEEDS_SELECTION);
    return;
  }
  action();
}

// "select all" / "select none", as the action bar's button (and Ctrl+A).
function organiseVoiceSelect(all) {
  if (!organiseOpen) return;
  if (all) organiseGrid.selectAll();
  else organiseGrid.selectNone();
}

function organiseRotate(degrees) {
  const positions = organiseGrid.selectedPositions();
  if (!positions.length) return;
  OrganiseTiming.input("rotate", positions.length);
  organiseAct("rotate", { positions, degrees });
}

// Delete (the button, the Delete key): always asks first, unless it would
// leave no page at all, which is refused before the question. Deleting is
// one step of the draft, which Organise's Undo (or the toast's) takes back.
function organiseDelete() {
  return organiseDeletePositions(organiseGrid.selectedPositions(), { selection: true });
}

// A page's own mini bar: rotate or delete that page alone, whatever is
// selected (the selection is left as it was).
function organisePageAction(action, position) {
  if (!organiseOpen) return;
  if (action === "rotate-left" || action === "rotate-right") {
    OrganiseTiming.input("rotate", 1);
    organiseAct("rotate", { positions: [position], degrees: action === "rotate-left" ? -90 : 90 }, { keepSelection: true });
  } else if (action === "delete") {
    organiseDeletePositions([position], { selection: false });
  }
}

// `selection`: these are the selected pages (the toolbar, the Delete key),
// not one page's own Delete, which leaves the rest of the selection alone.
async function organiseDeletePositions(positions, { selection }) {
  if (!organiseOpen || !positions.length || isPageChangeBusy() || OrganiseDeleteDialog.isOpen()) return;
  if (positions.length === organiseGrid.pageCount()) {
    showToast(ORGANISE_REASONS.every_page);
    return;
  }
  const confirmed = await OrganiseDeleteDialog.open({
    pages: positions.map((position) => organiseGrid.pageView(position)),
    selection,
  });
  if (!confirmed) {
    organiseGrid.focusCurrent();
    return;
  }
  OrganiseTiming.input("delete", positions.length);
  const view = organiseAct("delete", { positions }, { keepSelection: !selection });
  // Focus where the deleted pages were: the page now in the first one's place.
  if (view && view.ok) organiseGrid.focusPosition(Math.min(positions[0], organiseGrid.pageCount() - 1));
  if (view && view.ok && view.changed) {
    showOrganiseUndoToast(`Deleted ${organisePlural(positions.length, "page", "pages")}`);
  }
}

let organiseExtracting = false;

// Extract… (needs a selection): the pages as a new PDF, by a file job, in
// its dialog (organise-extract.js), the draft untouched. Then "Saved <name>
// beside the original" with Open and Show in folder; with "Also delete"
// ticked, the pages are deleted as one step of the draft (no question: the
// tick was the answer) and the toast offers Undo instead of Open.
async function organiseExtract() {
  const positions = organiseGrid.selectedPositions();
  if (!organiseOpen || !positions.length || organiseExtracting || isPageChangeBusy()) return;
  organiseExtracting = true;
  try {
    // Extract reads Python's draft by position.
    await organiseSettled();
    const done = await OrganiseExtractDialog.open({ positions });
    if (!done || !organiseOpen) {
      if (organiseOpen) organiseGrid.focusCurrent();
      return;
    }
    const { path, name, where } = done.result;
    const saved = `Saved ${name}${savePlaceClause(where)}`;
    const showInFolder = { label: "Show in folder", onAction: () => showFileJobOutput(path) };
    if (done.alsoDelete) {
      const view = organiseAct("delete", { positions });
      if (view && view.ok && view.changed) {
        organiseGrid.focusPosition(Math.min(positions[0], organiseGrid.pageCount() - 1));
        showOrganiseToast(`${saved} and removed ${positions.length === 1 ? "it" : "them"} here`, {
          actions: [{ label: "Undo", onAction: () => organiseUndo() }, showInFolder],
          durationMs: ORGANISE_FILE_TOAST_MS,
        });
        return;
      }
    }
    organiseGrid.focusCurrent();
    showOrganiseToast(saved, {
      actions: [{ label: "Open", onAction: () => organiseHooks.openOutput(path) }, showInFolder],
      durationMs: ORGANISE_FILE_TOAST_MS,
    });
  } finally {
    organiseExtracting = false;
  }
}

// Insert…'s file: chosen in the Open dialog (PDFs, images, e-books) and opened
// in Python, a protected PDF asking for its password (password-dialog.js;
// only held in memory, with the file). `Api.organise_add_source`'s answer, or
// null when cancelled or when the file can't be used (the toast says why).
async function chooseInsertSource() {
  const picked = await ensureOpenFileDialog("organise").open({ dir: null, kind: "insert", title: "Insert pages from" });
  if (!picked || !picked.path || !organiseOpen) return null;
  let answer = await callApi("organise_add_source", picked.path);
  if (!answer.ok && answer.reason === "password") {
    answer = await PasswordDialog.ask({
      name: answer.name,
      attempt: async (password) => {
        const retry = await callApi("organise_add_source", picked.path, password);
        if (!retry.ok && retry.reason === "wrong_password") return { error: retry.error };
        return { done: retry };
      },
    });
    if (!answer) return null;
  }
  if (!answer.ok) {
    showToast(answer.error);
    return null;
  }
  return answer;
}

function forgetInsertSource(source) {
  callApi("organise_forget_source", source).catch((err) => console.error("organise: letting go of a file", err));
}

let organiseInserting = false;

// Insert… (always available): a file, then where its pages go, then every
// page of it is put in as one step of the draft, selected and scrolled to,
// each with the "New" pill until Done. From the "+" between two pages,
// `gap` is that place, already chosen.
async function organiseInsert({ gap = null } = {}) {
  if (!organiseOpen || organiseInserting || isPageChangeBusy()) return;
  organiseInserting = true;
  try {
    const source = await chooseInsertSource();
    if (!source || !organiseOpen) {
      if (source) forgetInsertSource(source.source);
      if (organiseOpen) organiseGrid.focusCurrent();
      return;
    }
    const chosen = await OrganiseInsertDialog.open({
      source,
      positions: organiseGrid.selectedPositions(),
      total: organiseGrid.pageCount(),
      preset: gap,
      choose: chooseInsertSource,
      forget: forgetInsertSource,
    });
    if (!chosen) {
      organiseGrid.focusCurrent();
      return;
    }
    OrganiseTiming.input("insert", chosen.pages);
    const view = organiseAct("insert", { source: chosen.source, gap: chosen.gap, count: chosen.pages });
    if (view && view.ok && view.changed) {
      showOrganiseUndoToast(`Inserted ${organisePlural(chosen.pages, "page", "pages")} from ${chosen.name}`);
    }
  } finally {
    organiseInserting = false;
  }
}

// After an Undo or Redo from somewhere that is gone now (the toast's button),
// the keyboard goes back to the grid rather than being lost.
function keepOrganiseFocus() {
  if (!organiseView.contains(document.activeElement)) organiseGrid.focusCurrent();
}

// Undo and Redo take the same path as an action: the page shows the plan it
// already has for that step, then Python is asked.
function organiseUndo() {
  organiseStepHistory("undo", OrganisePlan.undo, "can_undo");
}

function organiseRedo() {
  organiseStepHistory("redo", OrganisePlan.redo, "can_redo");
}

function organiseStepHistory(kind, step, can) {
  if (!organiseOpen || !OrganisePlan.counts(organiseHistory)[can] || isPageChangeBusy()) return;
  OrganiseTiming.input(kind, 0);
  const moved = step(organiseHistory);
  if (moved) {
    organiseHistory = moved;
    organiseGrid.render(OrganisePlan.current(moved));
    updateOrganiseChrome();
  }
  const expected = moved ? OrganisePlan.current(moved) : null;
  queueOrganiseStep({ kind, call: [`organise_${kind}`], expected, pages: 0 });
  keepOrganiseFocus();
}

// Applies the draft (Python's organise_done) under the busy card. Null when
// it failed, after saying so: the draft and the grid stay as they were, and
// its thumbnails load again. The reader's state Done answers is adopted
// (reading-state.js's adoptState), as is every other one Organise is answered with.
async function applyOrganiseDraft(options) {
  organiseGrid.freeze();
  let state = null;
  try {
    // Python has every step first: the card is already up meanwhile.
    state = await runPageChange(async () => {
      await organiseSettled();
      return callApi("organise_done");
    }, options);
  } catch (err) {
    console.error("Applying the page changes failed:", err);
    state = { error: ORGANISE_APPLY_FAILED };
  }
  if (state && !state.error) return adoptState(state);
  if (state) showToast(state.error);
  organiseGrid.thaw();
  return null;
}

// Done (and the spoken "done"): apply the draft to the open PDF and go back
// to reading, wherever Organise was started. Nothing is saved and nothing is
// asked: the changes are unsaved, like a new highlight, which the header's
// dot and the window title show, and "Save changes?" comes only on leaving.
// With nothing changed it just leaves: no snapshot, no busy card. With
// changes, the busy card, then the reader reloading on the changed document
// (page-change-busy.js), which also forgets any way back to Home. If applying
// fails the draft stays open, still bound for Home if it was.
async function finishOrganise() {
  if (!organiseOpen || isPageChangeBusy()) return;
  if (!organiseSteps()) {
    await organiseSettled();
    adoptState(await callApi("organise_done"));
    await organiseHooks.readyReader();
    closeOrganiseView();
    organiseHooks.stayInReader();
    return;
  }
  const state = await applyOrganiseDraft({});
  if (state && !state.pages_changed) {
    await organiseHooks.readyReader();
    closeOrganiseView();
    organiseHooks.stayInReader();
  }
}

// Cancel (and Esc, and the spoken "cancel"): back to reading without
// applying anything. With no changes it just leaves; with changes it asks
// first ("Discard your changes?"), and Keep editing returns to the grid as it
// was. Discarding drops the draft: no snapshot, no busy card, and the reader
// is exactly as it was before Organise opened.
async function cancelOrganise() {
  if (!organiseOpen || isPageChangeBusy() || OrganiseDiscardDialog.isOpen()) return;
  if (organiseSteps()) {
    const discard = await OrganiseDiscardDialog.open({ changes: organiseSteps() });
    if (!discard) {
      organiseGrid.focusCurrent();
      return;
    }
  }
  // The draft is dropped: steps not sent yet never are; one on its way lands
  // first.
  organiseEpoch += 1;
  await organiseSettled();
  const after = adoptState(await callApi("organise_cancel"));
  // Started from Home: Python has closed the PDF (opened only for this) and
  // Home comes back as it was. Organise stays on screen until Home replaces
  // it: the reader behind was never drawn and is never shown.
  if (organiseHooks.returnsHome() && !after.is_open) {
    closeOrganiseView({ keepOnScreen: true });
    organiseHooks.leaveForHome();
    return;
  }
  closeOrganiseView();
  if (organiseHooks.returnsHome()) organiseHooks.leaveForHome();
}

// Before the reader is left (Library, another PDF, the window closing): the
// draft is applied first, without a reload, so the unsaved-changes question
// that follows covers it. Answers the reader's new state (null when Organise
// wasn't open) and whether pages changed; null when applying failed.
async function applyOrganiseBeforeLeaving() {
  if (!organiseOpen) return { state: null, changed: false };
  let state;
  if (organiseSteps()) {
    state = await applyOrganiseDraft({ reload: false });
    if (!state) return null;
  } else {
    await organiseSettled();
    state = adoptState(await callApi("organise_done"));
  }
  closeOrganiseView();
  return { state, changed: Boolean(state.pages_changed) };
}

// Organise's keys, from anywhere in the view. True when the key was one.
function handleOrganiseKey(ev) {
  const ctrl = ev.ctrlKey || ev.metaKey;
  const key = ev.key.toLowerCase();
  if (ev.key === "Escape") {
    cancelOrganise();
    return true;
  }
  if (ctrl && !ev.altKey && key === "a") {
    organiseGrid.selectAll();
    return true;
  }
  if (ctrl && !ev.altKey && (key === "y" || (key === "z" && ev.shiftKey))) {
    organiseRedo();
    return true;
  }
  if (ctrl && !ev.altKey && key === "z") {
    organiseUndo();
    return true;
  }
  // A control keeps the keys it uses itself: the Select all box its Space,
  // the size slider its arrows, Home, End and Page Up/Down, a button its
  // Space and Enter. Every other key (Delete, Ctrl+arrows) still works the
  // grid, wherever a click left the focus.
  if (organiseControlKeepsKey(ev)) return false;
  return organiseGrid.handleKey(ev);
}

const ORGANISE_SLIDER_KEYS = new Set(["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"]);

function organiseControlKeepsKey(ev) {
  const target = ev.target;
  if (!target || !target.tagName) return false;
  const tag = target.tagName;
  const type = String(target.type || "").toLowerCase();
  if (tag === "INPUT" && type === "range") return ORGANISE_SLIDER_KEYS.has(ev.key) && !(ev.ctrlKey || ev.metaKey);
  if (tag === "INPUT" && type === "checkbox") return ev.key === " ";
  if (tag === "INPUT") return true; // a text field types its own keys
  if (tag === "BUTTON") return ev.key === " " || ev.key === "Enter";
  return false;
}

document.addEventListener("keydown", (ev) => {
  if (!organiseOpen || ev.defaultPrevented) return;
  // A dialog over the view (the delete confirmation, What can I say?) takes
  // its own keys.
  if (document.querySelector(".dialog-scrim:not([hidden])")) return;
  if (handleOrganiseKey(ev)) ev.preventDefault();
});

// aria-disabled, not disabled, so each keeps its tooltip saying why.
function onOrganiseButton(button, action) {
  button.addEventListener("click", () => {
    if (button.getAttribute("aria-disabled") === "true") return;
    action();
  });
}

onOrganiseButton(document.getElementById("organiseRotateLeftBtn"), () => organiseRotate(-90));
onOrganiseButton(document.getElementById("organiseRotateRightBtn"), () => organiseRotate(90));
onOrganiseButton(document.getElementById("organiseDeleteBtn"), () => organiseDelete());
onOrganiseButton(document.getElementById("organiseExtractBtn"), () => organiseExtract());
onOrganiseButton(document.getElementById("organiseInsertBtn"), () => organiseInsert());
onOrganiseButton(organiseUndoBtn, () => organiseUndo());
onOrganiseButton(organiseRedoBtn, () => organiseRedo());
organiseDoneBtn.addEventListener("click", () => finishOrganise());
organiseCancelBtn.addEventListener("click", () => cancelOrganise());
// Select all: ticked only when every page is; a click with only some
// selected selects them all, with all of them selected none.
organiseSelectAll.addEventListener("click", () => {
  if (organiseGrid.allSelected()) organiseGrid.selectNone();
  else organiseGrid.selectAll();
  organiseSelectAll.checked = organiseGrid.allSelected();
});
