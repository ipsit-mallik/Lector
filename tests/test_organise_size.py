"""Organise pages' thumbnail size (frontend/pages/organise-size.js) and its
"· was N" labels (OrganisePlan.movedOriginals), run under Node.

The size: one CSS variable on the grid, applied at most once per animation
frame however many inputs arrive; the page being worked on kept where it is
on screen as the grid reflows, a whole gesture long (no drift from whole-pixel
scrolling); Ctrl + wheel gathered over a frame; the limits; the size stored
when the slider is let go and shortly after the wheel stops; a scroll by the
reader ends the hold.

Skipped when Node is not installed.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGES = Path(__file__).resolve().parents[1] / "frontend" / "pages"
SCRIPTS = [PAGES / "range-slider.js", PAGES / "organise-plan.js", PAGES / "organise-size.js"]

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

// A grid whose layout follows --thumb-size: the anchor page sits in row
// `row` of rows (size × 1.4142 + 40) tall, below the scroller's top by its
// offset minus the scroll (which, as in a browser, is whole pixels).
let frames = [];
const listeners = {};
const docListeners = {};
const style = { values: {}, writes: 0, setProperty(k, v) { this.values[k] = v; this.writes += 1; } };
const grid = { style };
const sizeNow = () => parseFloat(style.values["--thumb-size"] || "122");
const rowH = () => sizeNow() * 1.4142 + 40;
const scroller = {
  _top: 0,
  get scrollTop() { return this._top; },
  set scrollTop(v) { this._top = Math.max(0, Math.round(v)); (listeners.scroll || []).forEach((fn) => fn()); },
  addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
};
const anchor = { isConnected: true, row: 6, getBoundingClientRect() { const top = this.row * rowH() - scroller.scrollTop; return { top, bottom: top + rowH() }; } };
const input = {
  value: "122", min: "80", max: "220", classes: new Set(), styleProps: {},
  style: { setProperty(k, v) { input.styleProps[k] = v; } },
  classList: { add: (c) => input.classes.add(c), remove: (c) => input.classes.delete(c) },
  addEventListener(type, fn) { (listeners["input:" + type] = listeners["input:" + type] || []).push(fn); },
};
const fire = (type) => (listeners["input:" + type] || []).forEach((fn) => fn({ button: 0, clientX: 0 }));
const saves = [];
let now = 0;
const context = vm.createContext({
  console, Math, Number, String, JSON, Set, Map,
  performance: { now: () => now },
  setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout,
  requestAnimationFrame: (fn) => { frames.push(fn); return frames.length; },
  document: { addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); } },
});
for (const file of process.argv.slice(2)) vm.runInContext(fs.readFileSync(file, "utf8"), context);
context.__grid = grid; context.__scroller = scroller; context.__input = input; context.__anchor = anchor;
context.__save = (v) => saves.push(v);
const size = vm.runInContext(
  "createOrganiseSize({ grid: __grid, scroller: __scroller, input: __input, anchor: () => __anchor, save: __save })",
  context,
);
const runFrame = () => { const due = frames; frames = []; now += 16; due.forEach((fn) => fn(now)); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const scenarios = {
  async slider() {
    const out = {};
    size.restore(122, 80, 220);
    scroller.scrollTop = 900;
    const top0 = anchor.getBoundingClientRect().top;
    const writesBefore = style.writes;
    // Three inputs before a frame: one write, the last value.
    for (const v of ["130", "150", "171"]) { input.value = v; fire("input"); }
    out.framesAsked = frames.length;
    runFrame();
    out.writes = style.writes - writesBefore;
    out.size = style.values["--thumb-size"];
    out.fill = input.styleProps["--range-fill"];
    // A whole gesture, end to end and back, a frame per step.
    const tops = [];
    const path = [];
    for (let v = 171; v >= 80; v -= 3) path.push(v);
    for (let v = 80; v <= 220; v += 3) path.push(v);
    for (let v = 220; v >= 122; v -= 3) path.push(v);
    path.push(122);
    for (const v of path) { input.value = String(v); fire("input"); runFrame(); tops.push(anchor.getBoundingClientRect().top); }
    out.drift = Math.max(...tops.map((t) => Math.abs(t - top0)));
    out.endSize = style.values["--thumb-size"];
    out.savesWhileDragging = saves.length;
    fire("change");
    out.saved = saves.slice();
    // Beyond the limits: clamped.
    input.value = "500"; fire("input"); runFrame();
    out.clamped = style.values["--thumb-size"];
    return out;
  },
  async wheel() {
    const out = {};
    size.restore(122, 80, 220);
    // Two notches up (negative delta) in one frame: one change, 25px.
    size.wheel(-100); size.wheel(-100);
    runFrame();
    out.afterNotches = style.values["--thumb-size"];
    out.slider = input.value;
    // A touchpad's small deltas add up rather than being lost.
    for (let i = 0; i < 4; i++) { size.wheel(-2); runFrame(); }
    out.afterSmall = style.values["--thumb-size"];
    // Far past the end, then back: answers at once.
    size.wheel(-100000); runFrame();
    out.atMax = style.values["--thumb-size"];
    size.wheel(16); runFrame();
    out.backDown = style.values["--thumb-size"];
    out.savedYet = saves.length;
    await sleep(650);
    out.savedAfterPause = saves.slice();
    return out;
  },
  async wheelThenSlider() {
    const out = {};
    size.restore(122, 80, 220);
    // A mouse notch down: 12.5px wanted, 12 used, half a pixel's wheel left.
    size.wheel(100); runFrame();
    out.afterNotch = style.values["--thumb-size"];
    // The slider then goes where it is dragged, whatever the wheel left.
    input.value = "200"; fire("input"); runFrame();
    out.afterSlider = [style.values["--thumb-size"], input.value];
    // A notch again, then Organise closes and opens again at 150: nothing
    // of the old wheel is owed, so half a notch up is +1px (150.5 rounds up).
    size.wheel(100); runFrame();
    size.restore(150, 80, 220);
    size.wheel(-4); runFrame();
    out.afterReopen = style.values["--thumb-size"];
    // And the limits it was given are the ones it reports.
    size.restore(150, 80, 300);
    out.limits = size.limits();
    return out;
  },
  async scrollEndsTheHold() {
    size.restore(122, 80, 220);
    scroller.scrollTop = 900;
    input.value = "140"; fire("input"); runFrame();
    const held = anchor.getBoundingClientRect().top;
    // The reader scrolls: the next change keeps the page where it is now.
    scroller.scrollTop = 1200;
    const moved = anchor.getBoundingClientRect().top;
    input.value = "160"; fire("input"); runFrame();
    return { held, moved, after: anchor.getBoundingClientRect().top };
  },
  async moved() {
    const P = vm.runInContext("OrganisePlan", context);
    const doc = (i) => ({ key: `doc:${i}`, source: "doc", index: i, turn: 0, new: false });
    const ins = (i) => ({ key: `insert-0:${i}`, source: "insert-0", index: i, turn: 0, new: true });
    const label = (plan, prefer = []) => Object.fromEntries(P.movedOriginals(plan, new Set(prefer)));
    return {
      none: label([0, 1, 2, 3].map(doc)),
      deleted: label([0, 2, 3].map(doc)),
      inserted: label([doc(0), ins(0), ins(1), doc(1), doc(2)]),
      oneToEnd: label([1, 2, 3, 0].map(doc)),
      blockMoved: label([2, 3, 0, 1, 4].map(doc), ["doc:0", "doc:1"]),
      swapPreferred: label([0, 2, 1, 3].map(doc), ["doc:1"]),
      swapOther: label([0, 2, 1, 3].map(doc), ["doc:2"]),
      reversed: Object.keys(label([3, 2, 1, 0].map(doc))).length,
    };
  },
};

scenarios[process.env.SCENARIO]().then(
  (out) => process.stdout.write(JSON.stringify(out)),
  (err) => { process.stderr.write(String(err && err.stack)); process.exit(1); },
);
"""


class _Harness:
    harness: Path

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.harness = Path(tmp.name) / "organise-size-harness.js"
        cls.harness.write_text(HARNESS, encoding="utf-8")

    def run_scenario(self, name: str) -> dict:
        result = subprocess.run(
            ["node", str(self.harness), *map(str, SCRIPTS)],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            env={**os.environ, "SCENARIO": name},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class OrganiseSizeTests(_Harness, unittest.TestCase):
    def test_inputs_are_applied_once_a_frame_to_one_variable(self):
        out = self.run_scenario("slider")
        self.assertEqual(out["framesAsked"], 1)  # three inputs, one frame asked for
        self.assertEqual(out["writes"], 1)  # and one write in it, the last value
        self.assertEqual(out["size"], "171px")
        self.assertAlmostEqual(float(out["fill"]), (171 - 80) / 140)

    def test_the_page_stays_put_end_to_end_and_back(self):
        out = self.run_scenario("slider")
        # Whole-pixel scrolling, held against the gesture's start: under a
        # pixel however long the gesture.
        self.assertLess(out["drift"], 1)
        self.assertEqual(out["endSize"], "122px")

    def test_the_size_is_stored_when_the_slider_is_let_go_and_kept_in_limits(self):
        out = self.run_scenario("slider")
        self.assertEqual(out["savesWhileDragging"], 0)
        self.assertEqual(out["saved"], [122])
        self.assertEqual(out["clamped"], "220px")

    def test_ctrl_wheel(self):
        out = self.run_scenario("wheel")
        self.assertEqual(out["afterNotches"], "147px")  # 200px of wheel up: +25px
        self.assertEqual(out["slider"], "147")  # the slider follows
        self.assertEqual(out["afterSmall"], "148px")  # 8px of touchpad: +1px, not lost
        self.assertEqual(out["atMax"], "220px")
        self.assertEqual(out["backDown"], "218px")  # at once, nothing owed from the overshoot
        self.assertEqual(out["savedYet"], 0)
        self.assertEqual(out["savedAfterPause"], [218])  # once, after the wheel stops

    def test_the_slider_wins_over_wheel_movement_left_over(self):
        # Regression: one Ctrl + wheel notch left half a pixel's worth of
        # wheel that replaced every later slider value, so the slider snapped
        # back, in this session and the next.
        out = self.run_scenario("wheelThenSlider")
        self.assertEqual(out["afterNotch"], "110px")
        self.assertEqual(out["afterSlider"], ["200px", "200"])
        self.assertEqual(out["afterReopen"], "151px")
        self.assertEqual(out["limits"], {"min": 80, "max": 300})

    def test_a_scroll_by_the_reader_ends_the_hold(self):
        out = self.run_scenario("scrollEndsTheHold")
        self.assertNotEqual(out["held"], out["moved"])
        self.assertAlmostEqual(out["after"], out["moved"], delta=1)


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class MovedPagesTests(_Harness, unittest.TestCase):
    def test_was_labels(self):
        out = self.run_scenario("moved")
        self.assertEqual(out["none"], {})
        self.assertEqual(out["deleted"], {})  # a delete moves nothing
        self.assertEqual(out["inserted"], {})  # nor does an insert
        self.assertEqual(out["oneToEnd"], {"doc:0": 1})  # only the page moved
        self.assertEqual(out["blockMoved"], {"doc:0": 1, "doc:1": 2})
        # A page swapped with its neighbour: the one the move was made with.
        self.assertEqual(out["swapPreferred"], {"doc:1": 2})
        self.assertEqual(out["swapOther"], {"doc:2": 3})
        self.assertEqual(out["reversed"], 3)  # all but one


if __name__ == "__main__":
    unittest.main()
