"""The voice accuracy test set, shared by `record_voice_testset.py` (which
records it) and `eval_voice.py` (which scores the recognizer against it).

Developer tooling only: nothing in `src/` imports this, and the recordings it
describes live under `tests/voice_testset/`, which is gitignored: the
developer's own voice in `ipsit/` (the default for both scripts), and any
other set (a synthetic one, say) in a folder of its own beside it, so two
kinds of recording are never scored as one.

A manifest entry the recorder wrote carries `SOURCE_KEY: RECORDER_SOURCE`.
The recorder counts only those as done, so clips put in a folder some other
way (generated speech, copies) are never mistaken for recordings of a voice.

What gets recorded, and why:

* **Every phrase in the "What can I say?" registry** (`voice/reference.py`),
  because that list is the app's promise of what works. A phrase with a
  placeholder is filled with a real value (a page number, a row number, a
  colour, an opacity), because a placeholder cannot be spoken.
* **Ten highlight phrases** taken from the sample PDF's first page, said with
  the different markup triggers, because highlighting is the one command
  whose words come from the page rather than from the grammar.
* **Each prompt `REPEATS` times**, so one cough does not decide a phrase's
  accuracy.

A prompt carries the screen (`context`) it is spoken on, so the evaluator
builds the grammar that screen would have and resolves the result through the
same `router.resolve` the app uses.
"""
from __future__ import annotations

import json
import random
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lector.features.voice import command_grammar as grammar  # noqa: E402
from lector.features.voice import reference, router  # noqa: E402

TESTSET_ROOT = ROOT / "tests" / "voice_testset"
TESTSET_DIR = TESTSET_ROOT / "ipsit"
MANIFEST_NAME = "manifest.json"
# Stamped on each manifest entry `record_voice_testset.py` writes.
SOURCE_KEY = "source"
RECORDER_SOURCE = "record_voice_testset"
SAMPLE_PDF_NAME = "sample.pdf"
RESULTS_NAME = "results.tsv"

SAMPLE_RATE = 16000
REPEATS = 3

# Enough pages that every number in `PAGE_NUMBERS` is a real page, so a
# grammar built from the open document's page count can hear all of them.
SAMPLE_PAGE_COUNT = 120
# One per repeat of each "go to page" phrasing, cycled through in order, so
# the six phrasings x three repeats cover one-, two- and three-word numbers.
PAGE_NUMBERS = (3, 7, 12, 19, 24, 38, 47, 56, 63, 71, 88, 105)
ROW_NUMBERS = (2, 5, 8)
OPACITY_SAMPLES = (40, 60, 80)

KIND_COMMAND = "command"
KIND_PAGE = "page"
KIND_HIGHLIGHT = "highlight"

# The sample page. Original prose in ordinary words, so the test measures the
# recognizer rather than its lexicon's coverage of rare names.
SAMPLE_TEXT = (
    "The old harbour wakes slowly on winter mornings. Fishing boats rock "
    "against the stone wall while the tide turns, and gulls circle above the "
    "market looking for scraps. By seven o'clock the bakery on the corner has "
    "opened its doors, and the smell of fresh bread drifts down to the water.",
    "Most visitors come for the lighthouse, which has stood at the end of the "
    "pier for nearly two hundred years. Its keeper retired long ago, but the "
    "lamp still turns every night, guiding small ships past the rocks that "
    "line the northern shore. On a clear evening you can see its beam from "
    "the hills behind the town.",
    "Life here follows the weather more than the clock. When a storm comes in "
    "from the west, the shops close early and families gather in the kitchen "
    "to wait for the wind to pass. In summer the streets fill with music, and "
    "children run barefoot along the sand until the sun goes down.",
    "Anyone who stays for more than a week begins to notice the quiet "
    "patterns of the place: the same faces at the morning market, the same "
    "boats returning in the afternoon, and the same gentle bell that rings "
    "from the chapel when the fishing fleet is safely home.",
)

# (trigger, words from SAMPLE_TEXT, colour or None). The triggers are the
# grammar's own (`command_grammar`'s *_TRIGGERS), across all three styles,
# the sentence variants, and the "... in <colour>" form.
HIGHLIGHT_SPECS: tuple[tuple[str, str, str | None], ...] = (
    ("highlight", "fishing boats rock", None),
    ("underline", "smell of fresh bread", None),
    ("strike through", "gulls circle above the market", None),
    ("highlight sentence", "the lamp still turns every night", None),
    ("highlight", "guiding small ships past the rocks", "green"),
    ("underline", "storm comes in from the west", "blue"),
    ("strike out", "children run barefoot", None),
    ("highlight this sentence", "the same faces at the morning market", None),
    ("underline sentence", "the shops close early", None),
    ("highlight", "gentle bell that rings", "pink"),
)


@dataclass(frozen=True)
class Prompt:
    """One thing to say. `id` is stable across runs, so recording resumes and
    results from different configurations line up item by item."""

    id: str
    text: str
    context: str
    kind: str
    repeat: int

    @property
    def file(self) -> str:
        return f"{self.id}.wav"


_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS_WORDS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def number_words(n: int) -> str:
    """`n` (0-999) as the words a reader says: 47 -> "forty seven",
    105 -> "one hundred and five". Vosk returns numbers as words, and
    `command_grammar` reads exactly these forms back."""
    if not 0 <= n <= 999:
        raise ValueError(f"out of range: {n}")
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return _TENS_WORDS[tens] + ("" if ones == 0 else f" {_ONES[ones]}")
    hundreds, rest = divmod(n, 100)
    head = f"{_ONES[hundreds]} hundred"
    return head if rest == 0 else f"{head} and {number_words(rest)}"


def normalize(text: str) -> str:
    """The comparison form: what `command_grammar` itself reduces speech to."""
    return " ".join(grammar._normalize(text))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48]


def _preferred_context(contexts: list[str]) -> str:
    """The screen a phrase is evaluated on: the reader when it works there
    (the largest grammar, so the hardest test), otherwise its first screen."""
    return router.READING if router.READING in contexts else contexts[0]


def _fill(pattern: str, repeat: int, counter: int) -> tuple[str, str]:
    """`(spoken text, kind)` for a registry pattern, with a real value in its
    placeholder. `counter` spreads values across a pattern's repeats."""
    if reference.PAGE in pattern:
        number = PAGE_NUMBERS[counter % len(PAGE_NUMBERS)]
        return pattern.replace(reference.PAGE, number_words(number)), KIND_PAGE
    if reference.NUMBER in pattern:
        number = ROW_NUMBERS[repeat % len(ROW_NUMBERS)]
        return pattern.replace(reference.NUMBER, number_words(number)), KIND_COMMAND
    if reference.COLOR in pattern:
        color = grammar.HIGHLIGHT_COLORS[counter % len(grammar.HIGHLIGHT_COLORS)]
        return pattern.replace(reference.COLOR, color), KIND_COMMAND
    if reference.OPACITY in pattern:
        value = OPACITY_SAMPLES[repeat % len(OPACITY_SAMPLES)]
        return pattern.replace(reference.OPACITY, number_words(value)), KIND_COMMAND
    return pattern, KIND_COMMAND


def _registry_phrases() -> list[tuple[str, str]]:
    """`(phrase, context)` for every distinct phrase in the registry, except
    the `{words}` ones (the highlight prompts cover those with real words)."""
    seen: dict[str, str] = {}
    for command in reference.commands(router.READING):
        for phrase in command["phrases"]:
            key = phrase.lower()
            if reference.WORDS in phrase or key in seen:
                continue
            seen[key] = _preferred_context(command["contexts"])
    return list(seen.items())


def highlight_text(trigger: str, words: str, color: str | None) -> str:
    return f"{trigger} {words}" + (f" in {color}" if color else "")


def build_prompts(repeats: int = REPEATS) -> list[Prompt]:
    """Every prompt in recording order: registry phrases first, each repeated
    back to back (saying a phrase three times in a row is how a reader would,
    too), then the highlight phrases."""
    prompts: list[Prompt] = []
    counter = 0
    for phrase, context in _registry_phrases():
        for repeat in range(repeats):
            text, kind = _fill(phrase, repeat, counter)
            counter += 1
            prompts.append(Prompt(f"{kind}-{_slug(text)}-r{repeat}", text, context, kind, repeat))
    for trigger, words, color in HIGHLIGHT_SPECS:
        text = highlight_text(trigger, words, color)
        for repeat in range(repeats):
            prompts.append(
                Prompt(f"{KIND_HIGHLIGHT}-{_slug(text)}-r{repeat}", text, router.READING, KIND_HIGHLIGHT, repeat)
            )
    return prompts


def build_sample_pdf(path: Path) -> None:
    """The document the highlight prompts are read from: `SAMPLE_TEXT` on
    page 1, then numbered filler pages up to `SAMPLE_PAGE_COUNT`."""
    import pymupdf

    doc = pymupdf.open()
    try:
        first = doc.new_page()
        body = "\n\n".join(SAMPLE_TEXT)
        first.insert_textbox(pymupdf.Rect(56, 56, first.rect.width - 56, first.rect.height - 56), body,
                             fontsize=12, fontname="helv")
        for number in range(2, SAMPLE_PAGE_COUNT + 1):
            doc.new_page().insert_text((56, 80), f"Page {number}", fontsize=14, fontname="helv")
        doc.save(str(path))
    finally:
        doc.close()


def word_error_rate(reference_text: str, hypothesis: str) -> tuple[int, int]:
    """`(edits, reference word count)` by word-level Levenshtein distance.
    Returned as counts rather than a ratio so a whole run's WER is total edits
    over total words, not an average of per-utterance ratios."""
    ref, hyp = normalize(reference_text).split(), normalize(hypothesis).split()
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, start=1):
        current = [i] + [0] * len(hyp)
        for j, hyp_word in enumerate(hyp, start=1):
            substitution = previous[j - 1] + (ref_word != hyp_word)
            current[j] = min(previous[j] + 1, current[j - 1] + 1, substitution)
        previous = current
    return previous[-1], len(ref)


# Keys of a resolved command that describe how it was matched, not what it
# does: two commands that differ only here are the same command.
_MATCH_DETAIL_KEYS = frozenset({"phrase", "matched", "score"})


def command_signature(command: dict | None) -> dict | None:
    """What a resolved command does, for comparing heard against expected."""
    if command is None:
        return None
    return {k: v for k, v in command.items() if k not in _MATCH_DETAIL_KEYS}


def load_manifest(directory: Path = TESTSET_DIR) -> dict:
    path = directory / MANIFEST_NAME
    if not path.exists():
        return {"sample_rate": SAMPLE_RATE, "items": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(manifest: dict, directory: Path = TESTSET_DIR) -> None:
    """Written to a temporary file and swapped in, so quitting mid-write
    never leaves a half-written manifest behind."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / MANIFEST_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    tmp.replace(path)


def manifest_entry(prompt: Prompt, device: dict | None = None) -> dict:
    """What the recorder writes for a take it saved, marker included, and the
    input device it was recorded on when known (`{"name", "host_api",
    "sample_rate"}`), so two sets recorded differently can be told apart."""
    entry = {**asdict(prompt), "file": prompt.file, SOURCE_KEY: RECORDER_SOURCE}
    if device:
        entry["device"] = dict(device)
    return entry


# Fixed, so `--sample N` picks the same phrases every time it is run.
SAMPLE_SEED = 20261218


def sample_prompts(prompts: list[Prompt], n: int, seed: int = SAMPLE_SEED) -> list[Prompt]:
    """`n` different phrases, chosen by a fixed seed, one take each (the
    first repeat), in recording order. The same `n` gives the same phrases
    on every run (while the registry is unchanged), so one sample can be
    recorded under two settings and compared take for take."""
    firsts = [p for p in prompts if p.repeat == 0]
    if not 0 < n <= len(firsts):
        raise ValueError(f"--sample must be between 1 and {len(firsts)}")
    chosen = {p.id for p in random.Random(seed).sample(firsts, n)}
    return [p for p in firsts if p.id in chosen]


@dataclass(frozen=True)
class FolderState:
    """Which of `prompts` a folder already holds, by who put them there."""

    recorded: tuple[str, ...]  # ids: the recorder's own takes, WAV present
    foreign: tuple[str, ...]   # ids: a WAV is there, but the recorder didn't write it
    remaining: tuple[str, ...]  # ids: nothing there yet


def folder_state(prompts: list[Prompt], manifest: dict, directory: Path) -> FolderState:
    """Sort `prompts` by what `directory` holds for each: a take the recorder
    made (its manifest entry carries the marker), a WAV of the same name that
    it did not make, or nothing."""
    marked = {item["id"] for item in manifest.get("items", ()) if item.get(SOURCE_KEY) == RECORDER_SOURCE}
    recorded, foreign, remaining = [], [], []
    for prompt in prompts:
        if not (directory / prompt.file).exists():
            remaining.append(prompt.id)
        elif prompt.id in marked:
            recorded.append(prompt.id)
        else:
            foreign.append(prompt.id)
    return FolderState(tuple(recorded), tuple(foreign), tuple(remaining))
