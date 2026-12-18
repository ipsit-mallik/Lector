"""Score the speech recognizer against the recorded test set, offline.

    python scripts/eval_voice.py --label baseline
    python scripts/eval_voice.py --label "small model" --model small --details

`--model` names a pinned model (`model_identity.PRESETS`): `lgraph`, the app's
(default), or `small`, the one it replaced, fetched for comparison with
`python scripts/fetch_vosk_model.py --model small`. Either must pass its
identity check before anything is scored.

Feeds every WAV in `tests/voice_testset/ipsit/` (`--dir` for another set; see
`record_voice_testset.py`)
through the app's own path: the real `VoiceEngine` (`start_listening` /
`stop_listening`, its worker thread, audio front-end and recognizer), with its
grammar set by the real `VoiceScope.refresh()` for the prompt's screen and the
sample PDF open, and the result resolved by `router.resolve` exactly as the
bridge does. The only stand-in is the microphone: a stream that plays the WAV
into the engine's own audio callback instead of a sound card.

Prints one line per run, and appends it to `tests/voice_testset/results.tsv`
so configurations can be compared side by side:

* **command accuracy** — the command the app would run equals the one the
  expected text resolves to (for highlights: the same words would be marked).
* **WER** — word error rate of the recognized text against the expected
  text, across the whole set.
* **decode** — average wall time per utterance from opening the stream to
  `stop_listening` returning, with the audio fed as fast as it decodes.
* **latency** — end of speech to resolved command, median and 90th
  percentile: how long after the speaker stops the command would run, if the
  key came up the moment speech ended. End of speech is the last window the
  app's own VAD (Silero) scores as speech. It adds up the audio still in the
  capture block when speech ends, any decoding the recognizer had not caught
  up on by then (audio is fed as fast as it decodes, so that is the time it
  took beyond real time, if any), the release tail the app keeps capturing
  after the key comes up (`capture.RELEASE_TAIL_SECONDS`; the recording
  already holds that audio, so it is added rather than waited for), and
  `stop_listening` plus `router.resolve`. A take the VAD hears no speech in
  has no latency and is left out of it.
* **RAM** — this process's peak working set, model loaded.

A recording whose expected phrase no longer resolves to a command on its
screen (a phrase since renamed) is skipped, and the count is printed.

Nothing here touches the network; `--offline` makes the run fail if anything
in it (the engine, Vosk, onnxruntime) tries to.
"""
from __future__ import annotations

import argparse
import collections
import ctypes
import datetime
import subprocess
import sys
import time
import types
import wave
from dataclasses import dataclass
from pathlib import Path

import offline_guard
import voice_testset as vt

from lector.bridge.vocabulary import VoiceScope
from lector.features.annotations import highlight_matcher
from lector.features.reading.document import PdfDocument
from lector.features.voice import audio_frontend, capture, model_identity, router
from lector.features.voice import engine as engine_module

# Everything on the sample page is "visible": the highlight prompts are all
# taken from it, and a real reader at fit-width sees most of a page.
FULL_PAGE_VIEWPORT = [{"page_index": 0, "y0": 0.0, "y1": 100000.0}]
# How often to check whether the engine's worker has taken the last chunk.
DRAIN_POLL_SECONDS = 0.005
# How long the engine's worker may take to decode what is queued before the
# run gives up on it: a worker that died would otherwise be waited on forever.
DRAIN_TIMEOUT_SECONDS = 30.0
TARGET_ACCURACY = 0.95
# Kaldi's verbosity: -2 silences warnings as well as info.
VOSK_QUIET = -2


# ------------------------------------------------------------------ #
# The microphone stand-in                                              #
# ------------------------------------------------------------------ #

class _WavStream:
    """`sounddevice.RawInputStream`'s shape, playing `_WavStream.pcm` into the
    callback in the engine's own block size: up to `split` bytes (a block
    boundary; all of it when None) the moment the stream starts, the rest on
    `feed_rest()`. `current` is the stream the engine last opened."""

    pcm: bytes = b""
    split: int | None = None
    current: "_WavStream | None" = None

    def __init__(self, samplerate, blocksize, dtype, channels, callback):
        if samplerate != vt.SAMPLE_RATE or channels != 1 or dtype != "int16":
            raise ValueError("the test set is 16 kHz mono int16")
        self._block_bytes = blocksize * 2
        self._callback = callback
        _WavStream.current = self

    def _split(self) -> int:
        return len(self.pcm) if self.split is None else self.split

    def _feed(self, data: bytes) -> None:
        for start in range(0, len(data), self._block_bytes):
            block = data[start:start + self._block_bytes]
            self._callback(block, len(block) // 2, None, None)

    def start(self) -> None:
        self._feed(self.pcm[:self._split()])

    def feed_rest(self) -> None:
        self._feed(self.pcm[self._split():])

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass


def _install_wav_microphone() -> None:
    sys.modules["sounddevice"] = types.SimpleNamespace(RawInputStream=_WavStream)


class _Core:
    """What `VoiceScope` reads from the bridge core: the open document and
    the engine. OCR is never reached (the sample PDF has a text layer)."""

    def __init__(self, doc: PdfDocument, voice: engine_module.VoiceEngine):
        self.doc = doc
        self.voice = voice
        self.ocr = None


# ------------------------------------------------------------------ #
# One utterance                                                        #
# ------------------------------------------------------------------ #

@dataclass(frozen=True)
class Outcome:
    item: dict
    heard: str
    correct: bool
    edits: int
    words: int
    seconds: float
    resolved: dict | None
    latency: float | None  # seconds, end of speech to resolved command


@dataclass(frozen=True)
class _Take:
    final: dict
    seconds: float  # stream opened -> stop_listening returned
    # Audio still in the capture block when speech ended, decoding not caught
    # up on by then, and the release tail; None when the VAD heard no speech.
    before_release: float | None
    released_at: float  # perf_counter() as stop_listening was called


def _read_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav:
        if wav.getframerate() != vt.SAMPLE_RATE or wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise ValueError(f"{path.name} is not 16 kHz mono 16-bit")
        return wav.readframes(wav.getnframes())


def end_of_speech(pcm: bytes, vad: audio_frontend.SileroVAD) -> int | None:
    """The sample where speech ends: just after the last VAD window scored as
    speech, or None if none is."""
    vad.reset()
    probabilities = vad.speech_probabilities(audio_frontend._pcm16_to_float(pcm))
    speech = [i for i, p in enumerate(probabilities) if p >= audio_frontend.VAD_DEFAULT_THRESHOLD]
    if not speech:
        return None
    return min((speech[-1] + 1) * audio_frontend.VAD_WINDOW_SAMPLES, len(pcm) // 2)


def _drain(engine) -> None:
    deadline = time.monotonic() + DRAIN_TIMEOUT_SECONDS
    while not engine._audio.empty():
        if time.monotonic() > deadline:
            raise TimeoutError(f"the engine decoded nothing for {DRAIN_TIMEOUT_SECONDS:.0f} s")
        time.sleep(DRAIN_POLL_SECONDS)


def _recognize(engine, scope: VoiceScope, finals: list, item: dict, pcm: bytes, eos: int | None) -> _Take:
    """Run one utterance through push-to-talk. The audio up to the capture
    block that holds the end of speech (`eos`, a sample) goes in first, timed
    against how long it lasts in real time; then the rest, then release."""
    scope.context = item["context"]
    scope.viewport = FULL_PAGE_VIEWPORT if item["context"] == router.READING else []
    scope.refresh()
    total = len(pcm) // 2
    block = engine_module.BLOCK_SIZE
    split = None if eos is None else min(-(-eos // block) * block, total)
    _WavStream.pcm = pcm
    _WavStream.split = None if split is None else split * 2
    finals.clear()
    started = time.perf_counter()
    engine.start_listening()
    _drain(engine)
    to_block_end = time.perf_counter() - started
    if split is not None:
        _WavStream.current.feed_rest()
        _drain(engine)
    released_at = time.perf_counter()
    engine.stop_listening()
    seconds = time.perf_counter() - started
    before_release = None
    if split is not None:
        buffered = (split - eos) / vt.SAMPLE_RATE
        behind = max(0.0, to_block_end - split / vt.SAMPLE_RATE)
        before_release = buffered + behind + capture.RELEASE_TAIL_SECONDS
    final = finals[-1] if finals else {"text": "", "alternatives": []}
    return _Take(final, seconds, before_release, released_at)


def _outcome_key(doc: PdfDocument, command: dict | None):
    """What a command *does*. For a markup command that is the words it would
    mark, found the way `VoiceController.highlight_by_voice` finds them, so a
    query heard slightly differently that still marks the same words counts."""
    signature = vt.command_signature(command)
    if signature is None or "query" not in signature:
        return signature
    words = doc.words_as_shown(0)
    visible = list(range(len(words)))
    match = highlight_matcher.find_word_match([(0, words, visible)], signature["query"])
    span = None if match is None else (match.page_index, match.start_idx, match.end_idx)
    return {**{k: v for k, v in signature.items() if k != "query"}, "span": span}


def _evaluate(engine, scope, finals, doc, vad, directory: Path, item: dict) -> Outcome:
    pcm = _read_pcm(directory / item["file"])
    take = _recognize(engine, scope, finals, item, pcm, end_of_speech(pcm, vad))
    heard = take.final.get("text", "")
    resolved = router.resolve(item["context"], heard, take.final.get("alternatives"))["command"]
    resolved_at = time.perf_counter()
    latency = None if take.before_release is None else take.before_release + resolved_at - take.released_at
    expected = router.resolve(item["context"], item["text"])["command"]
    correct = expected is not None and _outcome_key(doc, resolved) == _outcome_key(doc, expected)
    edits, words = vt.word_error_rate(item["text"], heard)
    return Outcome(item, heard, correct, edits, words, take.seconds, resolved, latency)


# ------------------------------------------------------------------ #
# Reporting                                                            #
# ------------------------------------------------------------------ #

def peak_working_set_mb() -> float:
    """This process's peak RAM in MB, or 0 where that is not available."""
    if sys.platform != "win32":
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Bytes on macOS, kilobytes on Linux.
        return peak / (1024 * 1024 if sys.platform == "darwin" else 1024)

    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_ulong]
    if not kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return 0.0
    return counters.PeakWorkingSetSize / 1024 / 1024


def git_revision() -> str:
    try:
        rev = subprocess.run(["git", "describe", "--always", "--dirty"], cwd=vt.ROOT,
                             capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "?"
    return rev


def percentile(values: list[float], fraction: float) -> float:
    """The `fraction` quantile of `values` (nearest rank), or 0 if empty."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(fraction * len(ordered)) - 1))]


def summary(label: str, model: str, outcomes: list[Outcome], ram_mb: float, revision: str = "") -> dict:
    n = len(outcomes)
    edits = sum(o.edits for o in outcomes)
    words = sum(o.words for o in outcomes)
    latencies = [o.latency for o in outcomes if o.latency is not None]
    return {
        "time": datetime.datetime.now().isoformat(timespec="minutes"),
        "label": label,
        "revision": revision,
        "model": model,
        "n": n,
        "command_accuracy": sum(o.correct for o in outcomes) / n if n else 0.0,
        "wer": edits / words if words else 0.0,
        "decode_ms": 1000 * sum(o.seconds for o in outcomes) / n if n else 0.0,
        "latency_ms": 1000 * percentile(latencies, 0.5),
        "latency_p90_ms": 1000 * percentile(latencies, 0.9),
        "ram_mb": ram_mb,
    }


def format_line(row: dict) -> str:
    return (f"{row['label']:<28} {row['model']:<34} n={row['n']:<4} "
            f"cmd {row['command_accuracy']:6.1%}   WER {row['wer']:6.1%}   "
            f"decode {row['decode_ms']:6.0f} ms   "
            f"latency {row['latency_ms']:5.0f} ms (p90 {row['latency_p90_ms']:5.0f})   "
            f"RAM {row['ram_mb']:5.0f} MB")


def append_result(directory: Path, row: dict) -> bool:
    """Append `row` to the set's results.tsv. False, writing nothing, if the
    file's columns are not this version's (an older results.tsv): rows under
    the wrong header would read as the wrong numbers."""
    path = directory / vt.RESULTS_NAME
    columns = list(row)
    if path.exists():
        with path.open(encoding="utf-8") as existing:
            if existing.readline().rstrip("\n").split("\t") != columns:
                return False
    new = not path.exists()
    with path.open("a", encoding="utf-8") as out:
        if new:
            out.write("\t".join(columns) + "\n")
        out.write("\t".join(_cell(row[c]) for c in columns) + "\n")
    return True


def _cell(value) -> str:
    """One results.tsv cell: a float to four places, anything else as text
    with no tab or line break in it (a `--label` could hold either)."""
    if isinstance(value, float):
        return f"{value:.4f}"
    return " ".join(str(value).split())


def _intent(command: dict | None) -> str:
    return "nothing" if command is None else command["intent"]


def print_details(outcomes: list[Outcome]) -> None:
    """Every command (by expected intent) under `TARGET_ACCURACY`, with what
    it was heard as and what that resolved to."""
    by_intent: dict[str, list[Outcome]] = collections.defaultdict(list)
    for o in outcomes:
        by_intent[_intent(router.resolve(o.item["context"], o.item["text"])["command"])].append(o)
    weak = sorted(by_intent.items(), key=lambda kv: sum(o.correct for o in kv[1]) / len(kv[1]))
    print(f"\nCommands under {TARGET_ACCURACY:.0%}:")
    for intent, group in weak:
        accuracy = sum(o.correct for o in group) / len(group)
        if accuracy >= TARGET_ACCURACY:
            break
        print(f"  {intent:<28} {accuracy:6.1%}  ({len(group)} takes)")
        misses = collections.Counter(
            (o.item["text"], o.heard or "(nothing)", _intent(o.resolved)) for o in group if not o.correct
        )
        for (said, heard, became), count in misses.most_common(6):
            print(f"      said \"{said}\" -> heard \"{heard}\" -> {became}" + (f"  x{count}" if count > 1 else ""))


# ------------------------------------------------------------------ #
# Main                                                                 #
# ------------------------------------------------------------------ #

def _still_a_command(item: dict) -> bool:
    return router.resolve(item["context"], item["text"])["command"] is not None


def _items(manifest: dict, directory: Path, kinds: set[str] | None,
           limit: int | None) -> tuple[list[dict], list[dict]]:
    """`(items to score, stale items)`: stale ones were recorded for a phrase
    that no longer resolves to a command on its screen."""
    items = [i for i in manifest["items"] if (directory / i["file"]).exists()]
    if kinds:
        items = [i for i in items if i["kind"] in kinds]
    stale = [i for i in items if not _still_a_command(i)]
    items = [i for i in items if _still_a_command(i)]
    return (items[:limit] if limit else items), stale


def run(directory: Path, model_dir: Path, items: list[dict], progress: bool,
        model: model_identity.ModelSpec | None = None) -> list[Outcome]:
    _install_wav_microphone()
    engine = engine_module.VoiceEngine(model_dir=model_dir, model=model)
    if not engine._ensure_model():
        raise SystemExit(f"Could not load a speech model from {model_dir}: {engine.status()['error']}")
    # After the load, which sets its own level: Vosk warns on every grammar
    # build about page words its lexicon lacks ("o'clock"), which is expected
    # and would bury the results.
    import vosk

    vosk.SetLogLevel(VOSK_QUIET)
    finals: list = []
    engine.subscribe(lambda payload: finals.append(payload) if payload.get("final") else None)
    doc = PdfDocument()
    doc.open(str(directory / vt.SAMPLE_PDF_NAME))
    scope = VoiceScope(_Core(doc, engine))
    vad = audio_frontend.SileroVAD()
    if not vad.is_available():
        raise SystemExit("No VAD model, so no end of speech to time from. Run: python scripts/fetch_vad_model.py")
    outcomes = []
    try:
        for n, item in enumerate(items, start=1):
            outcomes.append(_evaluate(engine, scope, finals, doc, vad, directory, item))
            if progress and n % 25 == 0:
                print(f"  {n}/{len(items)}", file=sys.stderr)
    finally:
        doc.close()
        engine.shutdown()
    return outcomes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--label", default="current", help="names this configuration in the results")
    parser.add_argument("--dir", type=Path, default=vt.TESTSET_DIR)
    parser.add_argument("--model", choices=sorted(model_identity.PRESETS), default="lgraph",
                        help="lgraph: the app's model (default); small: the one it replaced")
    parser.add_argument("--kind", action="append", choices=(vt.KIND_COMMAND, vt.KIND_PAGE, vt.KIND_HIGHLIGHT))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--details", action="store_true", help="list commands under 95%% and their mishearings")
    parser.add_argument("--no-save", action="store_true", help="don't append to results.tsv")
    parser.add_argument("--offline", action="store_true",
                        help="fail on any network use in this process (offline_guard)")
    args = parser.parse_args()
    if args.offline:
        offline_guard.install()

    spec = model_identity.PRESETS[args.model]
    model_dir = engine_module.ASSETS_DIR / spec.folder
    found = model_identity.check(model_dir, spec)
    if found != model_identity.INSTALLED:
        print(f"{spec.name} is not installed at {model_dir} ({found}). "
              f"Run: python scripts/fetch_vosk_model.py --model {args.model}", file=sys.stderr)
        return 1

    manifest = vt.load_manifest(args.dir)
    items, stale = _items(manifest, args.dir, set(args.kind or ()), args.limit)
    if stale:
        print(f"Skipping {len(stale)} recording(s) of phrases that are no longer commands: "
              + ", ".join(sorted({repr(i['text']) for i in stale})), file=sys.stderr)
    if not items:
        print(f"No recordings in {args.dir}. Run: python scripts/record_voice_testset.py", file=sys.stderr)
        return 1
    outcomes = run(args.dir, model_dir, items, progress=True, model=spec)
    row = summary(args.label, spec.name, outcomes, peak_working_set_mb(), git_revision())
    print(format_line(row))
    for kind in (vt.KIND_COMMAND, vt.KIND_PAGE, vt.KIND_HIGHLIGHT):
        subset = [o for o in outcomes if o.item["kind"] == kind]
        if subset:
            part = summary(kind, "", subset, 0.0)
            print(f"    {kind:<10} n={part['n']:<4} cmd {part['command_accuracy']:6.1%}   WER {part['wer']:6.1%}")
    if not args.no_save and not append_result(args.dir, row):
        print(f"Not saved: {args.dir / vt.RESULTS_NAME} has other columns (an older version's). "
              "Move it aside to start a new one.", file=sys.stderr)
    if args.details:
        print_details(outcomes)
    if args.offline:
        print(f"offline: {len(offline_guard.attempts)} network attempts")
    return 1 if offline_guard.attempts else 0


if __name__ == "__main__":
    sys.exit(main())
