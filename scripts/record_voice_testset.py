"""Record the voice accuracy test set: walks you through every phrase in the
"What can I say?" registry, "go to page N" with several numbers, and ten
highlight phrases from a generated sample PDF, each `--repeats` times.

    python scripts/record_voice_testset.py

For each prompt: press Enter, say the phrase, press Enter again — the same
shape as holding the push-to-talk key. Saves 16 kHz mono WAVs, raw (exactly
what the microphone delivered, no processing), to `tests/voice_testset/ipsit/`
(gitignored; `--dir` for another folder), with `manifest.json` recording what
each one should say and the input device it was recorded on. Then score them
with `python scripts/eval_voice.py`.

Each take keeps half a second from before the first Enter and
`TAIL_SECONDS` after the second (the app keeps the same half second before a
key press, and a shorter tail after release; `voice/capture.py`), so a word
begun as Enter went down, or still dying away as it came up, is whole. A
take is then checked with the app's own voice-activity detector and recorded
again if its speech starts or ends within `EDGE_SECONDS` of either end (it
was cut off) or nothing was heard. Measured on the first two sets: 81% and
57% of takes ran into their last 100 ms, and those scored 49% and 59%
against 70% and 88% for the rest.

`--sample N` records N different phrases chosen by a fixed seed, one take
each: the same N picks the same phrases every time, so a sample can be
recorded twice (with Windows' audio enhancements on, then off, say) into two
folders and compared. `--like DIR` records the prompts another folder holds,
to re-record a set into a new folder.

Resumable: it starts by saying how many prompts the folder already has and how
many remain, and skips the ones recorded, so quitting part-way and running
again picks up where you stopped. `--redo ID` re-records one.

Only its own takes count as recorded: each entry it writes to the manifest is
marked as the recorder's (`voice_testset.SOURCE_KEY`). If the folder holds WAVs
for these prompts that it did not record (generated speech, copies from
elsewhere), it stops and says so rather than mixing them into your set or
recording over them.

The microphone is opened the way the app opens it (`capture.Microphone`: the
default input device, 16 kHz, mono, int16), so the recordings carry whatever
the app's own capture path does to the signal.

Developer tooling only; nothing here touches the network.
"""
from __future__ import annotations

import argparse
import datetime
import queue
import sys
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

import voice_testset as vt

from lector.features.voice import audio_frontend, capture

# Recordings this quiet or this loud are worth flagging straight away: the
# first is usually the wrong input device, the second clipping.
QUIET_PEAK_DBFS = -30.0
CLIP_PEAK_DBFS = -0.5
# Kept after the second Enter. Longer than the app's own release tail
# (`capture.RELEASE_TAIL_SECONDS`), so a take holds all the audio the app
# would have had and a little room besides.
TAIL_SECONDS = 0.4
# Speech this close to either end of a take means it was cut off there.
EDGE_SECONDS = 0.1
BLOCK = 800  # 50 ms at 16 kHz, the app's block


@dataclass(frozen=True)
class TakeCheck:
    """What the voice-activity detector found in one take. `problem` is why
    the take must be recorded again, or None."""

    lead_ms: float | None   # silence before the speech; None when none was heard
    trail_ms: float | None  # silence after it
    peak_dbfs: float
    problem: str | None


def peak_dbfs(pcm: bytes) -> float:
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    return 20 * np.log10(peak) if peak > 0 else float("-inf")


def check_take(pcm: bytes, vad: audio_frontend.SileroVAD) -> TakeCheck:
    """Find where the speech in `pcm` starts and ends, by the app's own VAD,
    and whether the take has to be recorded again."""
    peak = peak_dbfs(pcm)
    vad.reset()
    window = audio_frontend.VAD_WINDOW_SAMPLES
    speech = [i for i, p in enumerate(vad.speech_probabilities(audio_frontend._pcm16_to_float(pcm)))
              if p >= audio_frontend.VAD_DEFAULT_THRESHOLD]
    if not speech or peak < QUIET_PEAK_DBFS:
        return TakeCheck(None, None, peak, "Nothing was heard. Is this the right microphone?")
    total = len(pcm) // 2
    lead = speech[0] * window / vt.SAMPLE_RATE * 1000
    trail = max(0.0, (total - (speech[-1] + 1) * window) / vt.SAMPLE_RATE * 1000)
    edge = EDGE_SECONDS * 1000
    problem = None
    if lead < edge:
        problem = "The speech starts right at the beginning, so its start may be cut off."
    elif trail < edge:
        problem = "The speech runs to the very end, so its end may be cut off. Finish, then press Enter."
    return TakeCheck(lead, trail, peak, problem)


def input_device() -> dict:
    """The default input device, as the manifest records it."""
    import sounddevice

    info = sounddevice.query_devices(kind="input")
    return {
        "name": info["name"],
        "host_api": sounddevice.query_hostapis(info["hostapi"])["name"],
        "sample_rate": vt.SAMPLE_RATE,
    }


class Recorder:
    """The app's microphone (`capture.Microphone`), always open, so a take
    can start with the half second before Enter and end with a tail."""

    def __init__(self) -> None:
        self._mic = capture.Microphone(vt.SAMPLE_RATE, BLOCK)
        self._mic.open()

    def take(self) -> bytes:
        """Record from half a second ago until Enter, plus `TAIL_SECONDS`."""
        sink: queue.Queue = queue.Queue()
        self._mic.attach(sink, pre_roll=True)
        input("  ● recording — press Enter when done ")
        self._mic.wait_for_tail(TAIL_SECONDS)
        self._mic.detach()
        blocks = []
        while not sink.empty():
            blocks.append(sink.get_nowait())
        return b"".join(blocks)

    def close(self) -> None:
        self._mic.close()


def write_wav(path: Path, pcm: bytes) -> None:
    """Write the clip beside `path` and move it into place in one step, so a
    failed or interrupted write never leaves a partial clip under its name."""
    partial = path.with_name(path.name + ".partial")
    try:
        with wave.open(str(partial), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(vt.SAMPLE_RATE)
            out.writeframes(pcm)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def _ensure_sample_pdf(directory: Path) -> None:
    pdf = directory / vt.SAMPLE_PDF_NAME
    if not pdf.exists():
        vt.build_sample_pdf(pdf)


def _pending(prompts: list[vt.Prompt], state: vt.FolderState, redo: str | None) -> list[vt.Prompt]:
    if redo:
        return [p for p in prompts if p.id == redo]
    remaining = set(state.remaining)
    return [p for p in prompts if p.id in remaining]


def select_prompts(prompts: list[vt.Prompt], sample: int | None, like: Path | None) -> list[vt.Prompt]:
    """All prompts, `--sample N` of them, or the ones `--like DIR` holds."""
    if sample is not None:
        return vt.sample_prompts(prompts, sample)
    if like is not None:
        wanted = {item["id"] for item in vt.load_manifest(like).get("items", ())}
        return [p for p in prompts if p.id in wanted]
    return prompts


def foreign_clips_message(state: vt.FolderState, directory: Path) -> str:
    """Why the recorder won't start in a folder holding clips it didn't make."""
    examples = ", ".join(f"{i}.wav" for i in state.foreign[:3])
    more = f" and {len(state.foreign) - 3} more" if len(state.foreign) > 3 else ""
    return (
        f"{directory} already holds {len(state.foreign)} clip(s) for these prompts that this "
        f"recorder did not make ({examples}{more}): the manifest has no recorder mark for them.\n"
        "They are not counted as recorded, and they are not recorded over. Record into an empty "
        "folder with --dir, or move those clips out (to a folder of their own beside it) first."
    )


def describe_take(pcm: bytes, check: TakeCheck) -> str:
    seconds = len(pcm) / 2 / vt.SAMPLE_RATE
    line = f"  {seconds:.1f} s, peak {check.peak_dbfs:.0f} dBFS"
    if check.lead_ms is not None:
        line += f", {check.lead_ms:.0f} ms before the speech, {check.trail_ms:.0f} ms after"
    if check.problem is None and check.peak_dbfs > CLIP_PEAK_DBFS:
        line += "  ⚠ clipped — a little further from the mic?"
    return line


SKIP = "skip"
QUIT = "quit"


def _record_one(recorder: Recorder, vad: audio_frontend.SileroVAD) -> bytes | str:
    """The take the reader kept, or `SKIP` or `QUIT`."""
    while True:
        answer = input("  Enter = start · s = skip · q = quit > ").strip().lower()
        if answer in ("q", "s"):
            return {"q": QUIT, "s": SKIP}[answer]
        pcm = recorder.take()
        check = check_take(pcm, vad)
        print(describe_take(pcm, check))
        if check.problem:
            print(f"  ✗ {check.problem} Record it again.")
            continue
        if input("  Keep it? Enter = yes · r = record again > ").strip().lower() != "r":
            return pcm


def _keep_take(manifest: dict, prompt: vt.Prompt, directory: Path, device: dict, pcm: bytes) -> None:
    """The clip and its manifest entry, one straight after the other: a clip
    with no entry reads as one this recorder did not make (`folder_state`)."""
    write_wav(directory / prompt.file, pcm)
    _save_entry(manifest, prompt, directory, device)


def _save_entry(manifest: dict, prompt: vt.Prompt, directory: Path, device: dict) -> None:
    items = [item for item in manifest["items"] if item["id"] != prompt.id]
    entry = {**vt.manifest_entry(prompt, device), "recorded": datetime.date.today().isoformat()}
    manifest["items"] = [*items, entry]
    vt.save_manifest(manifest, directory)


def _record_session(pending: list[vt.Prompt], manifest: dict, directory: Path,
                    vad: audio_frontend.SileroVAD) -> None:
    """Record `pending` in order until done, quit or Ctrl-C. The microphone
    is closed however that ends, including when the device cannot be named."""
    recorder = Recorder()
    try:
        device = input_device()
        print(f"Microphone: {device['name']} ({device['host_api']})")
        print("Speak as you would to the app: normal voice, normal distance.\n")
        for n, prompt in enumerate(pending, start=1):
            print(f"[{n}/{len(pending)}]  ({prompt.context})   say:  \"{prompt.text}\"")
            take = _record_one(recorder, vad)
            if take == QUIT:
                break
            if take != SKIP:
                _keep_take(manifest, prompt, directory, device, take)
    except KeyboardInterrupt:
        print()
    finally:
        recorder.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repeats", type=int, default=vt.REPEATS)
    parser.add_argument("--dir", type=Path, default=vt.TESTSET_DIR)
    parser.add_argument("--redo", metavar="ID", help="re-record one prompt by its id")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--sample", type=int, metavar="N",
                       help="N different phrases, one take each, the same N every time")
    group.add_argument("--like", type=Path, metavar="DIR", help="the prompts another folder holds")
    args = parser.parse_args()

    try:
        prompts = select_prompts(vt.build_prompts(args.repeats), args.sample, args.like)
    except ValueError as err:
        print(err, file=sys.stderr)
        return 1
    if args.like is not None and not prompts:
        print(f"{args.like} has no prompts in its manifest.", file=sys.stderr)
        return 1

    args.dir.mkdir(parents=True, exist_ok=True)
    manifest = vt.load_manifest(args.dir)
    state = vt.folder_state(prompts, manifest, args.dir)
    print(f"Recording into {args.dir}")
    if state.foreign and not args.redo:
        print(foreign_clips_message(state, args.dir), file=sys.stderr)
        return 1
    print(f"{len(state.recorded)} of {len(prompts)} prompts already recorded here; "
          f"{len(state.remaining)} remain.")
    pending = _pending(prompts, state, args.redo)
    if args.redo and not pending:
        print(f"No prompt has the id {args.redo!r}; the ids are the WAV names without .wav.",
              file=sys.stderr)
        return 1
    if not pending:
        print("Nothing left to record. --redo ID re-records one.")
        return 0
    vad = audio_frontend.SileroVAD()
    if not vad.is_available():
        print("No VAD model, so takes can't be checked for cut-off speech. "
              "Run: python scripts/fetch_vad_model.py", file=sys.stderr)
        return 1
    _ensure_sample_pdf(args.dir)
    manifest.update(sample_rate=vt.SAMPLE_RATE, sample_pdf=vt.SAMPLE_PDF_NAME)
    _record_session(pending, manifest, args.dir, vad)
    done = len(vt.folder_state(prompts, manifest, args.dir).recorded)
    print(f"\n{done} of {len(prompts)} recorded in {args.dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
