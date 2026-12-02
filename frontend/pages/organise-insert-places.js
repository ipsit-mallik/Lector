// Where Insert pages can put the new pages, and how that is shown
// (docs/DESIGN_SYSTEM.md § "Organise pages" → "Insert"): the places a
// selection allows, the default, the preview strip's items, its caption, and
// how many columns the segmented control can afford. No DOM: the dialog
// (organise-insert.js) draws from these, and tests run them under Node
// (tests/test_organise_insert_places.py).
"use strict";

const OrganiseInsertPlaces = (() => {
  // The control's columns, widest first: one row, then rows of equal length
  // (2×2 for four places), then one column. Rows are never uneven, so three
  // places (Insert opened from a "+") that don't fit in one row go straight
  // to one column, not 2 + 1; four go to one column only if even two labels
  // side by side would clip.
  const COLUMN_STEPS = [4, 3, 2];

  // `positions`: the selection, 0-based, in any order. `total`: pages in the
  // draft. Each place has its `gap` (how many pages come before the new ones).
  // `preset`: the gap of the "+" between two pages that opened the dialog,
  // if one did: then the places are the start, that gap ("Before page N",
  // value "here") and the end, whatever is selected.
  function places(positions, total, preset = null) {
    const list = [{ value: "start", label: "At the start", gap: 0 }];
    if (preset !== null && preset !== undefined) {
      if (preset > 0 && preset < total) list.push({ value: "here", label: `Before page ${preset + 1}`, gap: preset });
      list.push({ value: "end", label: "At the end", gap: total });
      return list;
    }
    if (positions.length) {
      const first = Math.min(...positions);
      const last = Math.max(...positions);
      list.push({ value: "before", label: `Before page ${first + 1}`, gap: first });
      list.push({ value: "after", label: `After page ${last + 1}`, gap: last + 1 });
    }
    list.push({ value: "end", label: "At the end", gap: total });
    return list;
  }

  // The place chosen when the dialog opens: the "+"'s gap when it came from
  // one, else after the selection, else the end.
  function defaultPlace(positions, { preset = null, total = 0 } = {}) {
    if (preset !== null && preset !== undefined) {
      if (preset <= 0) return "start";
      return preset >= total ? "end" : "here";
    }
    return positions.length ? "after" : "end";
  }

  // The strip: the first and last page, the pages either side of the gap,
  // "…" for the pages between them (one page between is shown as itself),
  // and the new pages as one block. At most 7 items at any page count.
  // `selected`: a Set of 0-based positions.
  function preview(total, gap, count, selected) {
    const shown = [...new Set([1, gap, gap + 1, total])]
      .filter((page) => page >= 1 && page <= total)
      .sort((a, b) => a - b);
    const items = [];
    const page = (n) => ({ kind: "page", page: n, selected: selected.has(n - 1) });
    if (gap === 0) items.push({ kind: "insert", count });
    shown.forEach((n, i) => {
      const prev = shown[i - 1];
      if (prev !== undefined && n - prev === 2) items.push(page(prev + 1));
      else if (prev !== undefined && n - prev > 2) items.push({ kind: "gap" });
      items.push(page(n));
      if (n === gap) items.push({ kind: "insert", count });
    });
    return items;
  }

  function caption(gap, count, total) {
    const all = total + count;
    if (count === 1) return `Becomes page ${gap + 1} of ${all}`;
    return `Become pages ${gap + 1}–${gap + count} of ${all}`;
  }

  // `labelWidths`: each label's own width (at its selected weight).
  // `trackWidth`: inside the track's padding. `gap`: between segments.
  // `padX`: a segment's own horizontal padding and border.
  function columns(labelWidths, trackWidth, gap, padX) {
    const widest = Math.max(...labelWidths);
    const count = labelWidths.length;
    const steps = COLUMN_STEPS.filter((n) => n <= count && count % n === 0);
    const fits = steps.find((n) => (trackWidth - gap * (n - 1)) / n - padX >= widest);
    return fits || 1;
  }

  return { places, defaultPlace, preview, caption, columns };
})();
