// Organise pages' thumbnails (docs/DESIGN_SYSTEM.md § "Organise pages"):
// drawn lazily, as cells come near the visible part of the grid, a few at a
// time, and kept per source page and turn, never per position: a move,
// delete, undo or redo draws none.
//
// A turn shows at once: the image already on screen is rotated by CSS (over
// --dur-base), and the page drawn at its new turn is fetched in the
// background, then put in its place once the rotation has finished, turned
// back to 0 in the same frame, so nothing visibly changes. The image on
// screen is never cleared while one is on its way.
//
// Sized by CSS alone (organise.css, organise-size.js): each page is drawn
// once, at the largest thumbnail size times the screen's pixel ratio, and
// the grid's --thumb-size scales every image. A cell only records the shape
// of its image (--ar) and how much of its box's width it takes (--pw), so a
// size change runs no code per cell and asks Python for nothing.
"use strict";

// How many thumbnails are drawn at once; the rest wait their turn.
const ORGANISE_THUMB_CONCURRENCY = 3;
// A cell's box is --thumb-size wide and this many times as tall: an A4
// portrait page fills it; any other shape is fitted inside (organise.css).
const ORGANISE_BOX_RATIO = Math.SQRT2;
// The page's shape until its image arrives (portrait A4).
const ORGANISE_THUMB_PLACEHOLDER = { width: 1, height: Math.SQRT2 };

// `pageOf(cell)` is the page a cell shows now; `cellOf(key)` the cell of a
// page key, which is its source page ("source:index"); `turnMs()` how long
// a turn's rotation runs (0 under reduced motion).
function createOrganiseThumbs({ scroller, thumbnail, pageOf, cellOf, turnMs }) {
  const cache = new Map(); // "source:index" -> Map(turn -> {src, width, height})
  const inFlight = new Set(); // "source:index@turn"
  const queue = [];
  let drawing = 0;
  let frozen = false;

  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer.unobserve(entry.target);
      queue.push(entry.target);
    }
    drawQueued();
  }, { root: scroller, rootMargin: "400px 0px" });

  const sourceKey = (page) => `${page.source}:${page.index}`;
  const cached = (page, turn) => {
    const turns = cache.get(sourceKey(page));
    return (turns && turns.get(turn)) || null;
  };

  // ---- Fetching --------------------------------------------------------------

  function drawQueued() {
    while (!frozen && drawing < ORGANISE_THUMB_CONCURRENCY && queue.length) {
      const cell = queue.shift();
      const page = cell.isConnected ? pageOf(cell) : null;
      if (!page) continue;
      const wanted = `${sourceKey(page)}@${page.turn}`;
      if (inFlight.has(wanted)) continue; // painted when it arrives
      if (cached(page, page.turn)) {
        paint(cell, page);
        continue;
      }
      fetch(page, page.turn, wanted);
    }
  }

  function fetch(page, turn, wanted) {
    drawing += 1;
    inFlight.add(wanted);
    thumbnail(page, turn)
      .then((result) => {
        if (!result || !result.image) return;
        const turns = new Map(cache.get(sourceKey(page)) || []);
        turns.set(turn, { src: `data:image/jpeg;base64,${result.image}`, width: result.width, height: result.height });
        cache.set(sourceKey(page), turns);
      })
      .catch((err) => console.error("organise: a thumbnail failed", err))
      .finally(() => {
        drawing -= 1;
        inFlight.delete(wanted);
        const cell = cellOf(sourceKey(page));
        const now = cell && cell.isConnected ? pageOf(cell) : null;
        if (now) paint(cell, now);
        drawQueued();
      });
  }

  // Rotate: the page's image at its new turn, in the background, for a cell
  // whose page has been drawn (one never drawn is drawn at its turn when it
  // comes into view). One request per page, however often it is asked for.
  function fetchTurned(cell, page) {
    if (cell.thumbState.imgTurn === null || cached(page, page.turn)) return;
    if (inFlight.has(`${sourceKey(page)}@${page.turn}`) || queue.includes(cell)) return;
    queue.unshift(cell);
    drawQueued();
  }

  // ---- Painting --------------------------------------------------------------

  // The rotation nearest `current` that turns an image drawn at `drawn` to
  // show the page at `wanted`: a turn always goes the short way round.
  function nearestTurn(current, wanted, drawn) {
    const step = (((wanted - drawn) % 360) + 360) % 360;
    const base = current - (((current % 360) + 360) % 360);
    const options = [base + step - 360, base + step, base + step + 360];
    return options.reduce((best, deg) => (Math.abs(deg - current) < Math.abs(best - current) ? deg : best));
  }

  // The best image there is for `page`: drawn at its turn, else the one on
  // screen, else any drawn turn of it, else none (null).
  function bestTurn(page, shown) {
    if (cached(page, page.turn)) return page.turn;
    if (shown !== null && cached(page, shown)) return shown;
    const turns = cache.get(sourceKey(page));
    return turns && turns.size ? turns.keys().next().value : null;
  }

  // The page fitted into the box, as fractions of its width and height.
  function paperFit(thumb) {
    const { width, height } = thumb || ORGANISE_THUMB_PLACEHOLDER;
    const aspect = width / height;
    return { pw: Math.min(1, ORGANISE_BOX_RATIO * aspect), ph: Math.min(1, 1 / (ORGANISE_BOX_RATIO * aspect)) };
  }

  // A quarter turn of the image on screen stands it on its side, which may
  // not fit the box (or fill it): the scale that makes it as big as the page
  // drawn at its new turn will be, so the swap that follows changes nothing.
  function quarterTurnScale({ pw, ph }) {
    const wide = pw;
    const tall = ORGANISE_BOX_RATIO * ph;
    return Math.min(1 / tall, ORGANISE_BOX_RATIO / wide);
  }

  function setTurn(cell, deg, instant) {
    const state = cell.thumbState;
    const quarter = Math.abs(Math.round(deg / 90)) % 2 === 1;
    // The scale follows the image's shape as well as the turn: an image
    // arriving at the same turn (the placeholder's shape replaced by a
    // landscape page's) needs its own.
    const scale = Math.round((quarter ? quarterTurnScale(state.fit) : 1) * 10000) / 10000;
    if (deg === state.css && scale === state.scale && state.cssSet) return;
    const paper = cell.paper;
    if (instant) paper.style.transition = "none";
    paper.style.setProperty("--turn", `${deg}deg`);
    state.scale = scale;
    paper.style.setProperty("--turn-scale", String(state.scale));
    if (instant) {
      void paper.offsetWidth; // the turn lands before transitions come back
      paper.style.transition = "";
    }
    state.css = deg;
    state.cssSet = true;
  }

  // The visible page's top-left corner in its box, for the check
  // (organise.css): the margin round the page as it stands on screen,
  // turned and scaled, as fractions of the box's width and height. Set only
  // when it changes (an image arriving, a turn), never by a size change,
  // which the percentages in the CSS follow alone. It moves with a turn
  // (the same transition as the paper's) and jumps with an instant one.
  function placeCheck(cell, instant) {
    const state = cell.thumbState;
    const { pw, ph } = state.fit;
    const quarter = Math.abs(Math.round(state.css / 90)) % 2 === 1;
    const shownW = quarter ? ORGANISE_BOX_RATIO * ph * state.scale : pw;
    const shownH = quarter ? (pw * state.scale) / ORGANISE_BOX_RATIO : ph;
    const x = String(Math.round(((1 - shownW) / 2) * 10000) / 10000);
    const y = String(Math.round(((1 - shownH) / 2) * 10000) / 10000);
    if (state.checkAt === `${x} ${y}`) return;
    state.checkAt = `${x} ${y}`;
    const check = cell.check;
    if (instant) check.style.transition = "none";
    check.style.setProperty("--check-x", x);
    check.style.setProperty("--check-y", y);
    if (instant) {
      void check.offsetWidth; // the corner lands before transitions come back
      check.style.transition = "";
    }
  }

  function showImage(cell, turn, thumb) {
    const fit = paperFit(thumb);
    cell.thumbState.fit = fit;
    const { width, height } = thumb || ORGANISE_THUMB_PLACEHOLDER;
    cell.paper.style.setProperty("--pw", String(Math.round(fit.pw * 10000) / 10000));
    cell.paper.style.setProperty("--ar", String(Math.round((width / height) * 10000) / 10000));
    if (thumb && cell.img.src !== thumb.src) cell.img.src = thumb.src;
    cell.img.hidden = !thumb;
    cell.thumbState.imgTurn = thumb ? turn : null;
  }

  // Shows `page` in `cell`. A change of turn rotates the image on screen;
  // a better image takes its place only once that rotation has ended.
  function paint(cell, page) {
    const state = cell.thumbState;
    const turning = state.turn !== null && state.turn !== page.turn;
    state.turn = page.turn;
    if (turning) state.turnUntil = performance.now() + turnMs();
    const settling = performance.now() < state.turnUntil;
    const pick = settling && state.imgTurn !== null ? state.imgTurn : bestTurn(page, state.imgTurn);
    const swap = pick !== state.imgTurn || (pick === null && !state.cssSet);
    if (swap) showImage(cell, pick, pick === null ? null : cached(page, pick));
    setTurn(cell, nearestTurn(state.css, page.turn, pick ?? 0), swap || !turning);
    placeCheck(cell, swap || !turning);
    clearTimeout(state.settleTimer);
    if (settling && pick !== page.turn) {
      state.settleTimer = setTimeout(() => {
        const now = cell.isConnected ? pageOf(cell) : null;
        if (now) paint(cell, now);
      }, Math.max(0, state.turnUntil - performance.now()));
    }
  }

  return {
    observe: (cell) => observer.observe(cell),
    forget: (cell) => {
      observer.unobserve(cell);
      clearTimeout(cell.thumbState.settleTimer);
    },
    paint,
    fetchTurned,
    newState: () => ({
      imgTurn: null, css: 0, cssSet: false, turn: null, turnUntil: 0, settleTimer: 0, scale: 1, fit: paperFit(null),
      checkAt: null,
    }),
    // What the delete confirmation shows of a page: the image on screen (or
    // null) and the rotation it is shown at.
    view: (cell, page) => {
      const drawn = cell.thumbState.imgTurn;
      const thumb = drawn === null ? null : cached(page, drawn);
      return { thumb, turn: (((page.turn - (thumb ? drawn : 0)) % 360) + 360) % 360 };
    },
    freeze: () => { frozen = true; },
    thaw: () => {
      frozen = false;
      drawQueued();
    },
  };
}
