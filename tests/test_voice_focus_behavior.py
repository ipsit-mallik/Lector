"""Behaviour of frontend/js/voice.js's `trackWindowFocus`.

Python keeps the microphone open for push-to-talk's pre-roll only while a
Lector window is in front (`VoiceController.set_voice_focus`), and it learns
that from here: once on load, then on every focus, blur and visibility change.
A minimise is also reported to Python by the window itself, so a value this
side last sent can be stale. Repeats are therefore sent, not filtered out.
Each report carries a stamp that keeps rising, even across page loads, so
Python can drop one that arrives after a newer one.

Run under Node, the way tests/test_voice_keyboard_behavior.py runs voice.js:
loaded into a context with fake `window` and `document` objects. Skipped when
Node is not installed.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "frontend" / "js" / "voice.js"

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

function page({ focused = true, visibility = "visible", timeOrigin = 1000 } = {}) {
  const listeners = {};
  const on = (name, fn) => { (listeners[name] = listeners[name] || []).push(fn); };
  const fire = (name) => (listeners[name] || []).forEach((fn) => fn());
  const state = { focused, visibility };
  const document = {
    activeElement: null,
    hasFocus: () => state.focused,
    get visibilityState() { return state.visibility; },
    addEventListener: on,
  };
  let clock = 0;
  const performance = { timeOrigin, now: () => (clock += 0.5) };
  const context = vm.createContext({ window: { addEventListener: on }, document, performance });
  vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
  const sent = [];
  const stamps = [];
  vm.runInContext("this.track = (send) => trackWindowFocus(send);", context);
  context.track((value, stamp) => { sent.push(value); stamps.push(stamp); });
  return { sent, stamps, state, fire };
}

const results = {};
const check = (name, fn) => {
  try { results[name] = fn() === true || "assertion false"; }
  catch (err) { results[name] = `threw: ${err.message}`; }
};
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

check("a focused, visible page says so on load", () => same(page().sent, [true]));
check("an unfocused page says it is not in front", () => same(page({ focused: false }).sent, [false]));

check("blur says not in front", () => {
  const p = page();
  p.state.focused = false;
  p.fire("blur");
  return same(p.sent, [true, false]);
});

check("minimised (hidden) is not in front, even while focused", () => {
  const p = page();
  p.state.visibility = "hidden";
  p.fire("visibilitychange");
  return same(p.sent, [true, false]);
});

check("coming back is reported even if the last value sent was the same", () => {
  // Python heard the minimise from the window, not from here: this side's
  // last report was still "in front".
  const p = page();
  p.fire("focus");
  return same(p.sent, [true, true]);
});

check("every report is stamped later than the one before", () => {
  // Python drops a report no newer than one it applied: the calls run on
  // separate threads and can arrive out of order.
  const p = page();
  p.fire("blur");
  p.fire("focus");
  return p.stamps.length === 3 && p.stamps.every((t, i) => i === 0 || t > p.stamps[i - 1]);
});

check("a new page load stamps later than the old page did", () => {
  const before = page({ timeOrigin: 1000 });
  before.fire("blur");
  const after = page({ timeOrigin: 5000 });
  return after.stamps[0] > before.stamps[before.stamps.length - 1];
});

process.stdout.write(JSON.stringify(results));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
class TrackWindowFocusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        completed = subprocess.run(
            ["node", "-e", HARNESS, str(SCRIPT)],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        if completed.returncode != 0:
            raise AssertionError(f"harness failed:\n{completed.stderr}")
        cls.results = json.loads(completed.stdout)

    def test_every_scenario_passes(self):
        self.assertEqual(len(self.results), 7)
        for name, outcome in self.results.items():
            with self.subTest(scenario=name):
                self.assertIs(outcome, True, outcome)


if __name__ == "__main__":
    unittest.main()
