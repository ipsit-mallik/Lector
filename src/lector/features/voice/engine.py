"""Offline speech recognition: Vosk model + microphone capture.

The engine has two ways in, per `docs/PRD.md`'s "dual voice activation", and
they are independent — either, both, or neither may be running:

* **Push-to-talk** (Milestone 5). Silent until `start_listening()` is called,
  stopping the moment `stop_listening()` is. Building it first, on its own,
  is what let "does recognition work at all" be answered before "does
  always-on listening work" was asked.

* **Wake phrase** (Milestone 8). `start_wake_listening()` holds the
  microphone open against the one-phrase grammar in `wake.py` and, on hearing
  "Hey Lector", swaps in the full command vocabulary for a bounded window
  before falling back to idle. Only one of the two can hold the microphone at
  a time, so push-to-talk takes it over and hands it back — a reader who
  enables both is never made to choose between them in the moment.

Two deliberate shapes:

* **Grammar-constrained, not transcription.** `docs/TECH_STACK.md` picks Vosk
  precisely because it can be pinned to a small fixed vocabulary. A
  `KaldiRecognizer` given a JSON word list will only ever return words from
  that list, which turns "did it hear me correctly" from an open-ended
  accuracy problem into a closed-set one. `command_grammar.py` owns the
  vocabulary — it is derived there from the command phrasings themselves, so
  a synonym cannot be added without the recognizer also learning its words —
  and this module simply pins its recognizer to that list. A different word
  list can still be passed to the constructor, which is what the tests do.

* **The model loads off the caller's thread and its absence is not fatal.**
  `docs/PRD.md` requires the app to stay fully usable by mouse and keyboard
  when voice is unavailable (a skipped mic permission, a missing model), so a
  failure to load reports itself through `status()` rather than raising out of
  app startup. The load itself is several seconds of work and is started by
  `warm_up()` on a background thread, because doing it inside a bridge call
  makes that call outlive the page that issued it.

The microphone itself is `capture.Microphone`. It is open while a session
runs, and also, with no session, while the reader has push-to-talk on and a
Lector window in front ("standby", `set_standby`). Standby is what lets a
hold start with the half second before the key press, so a word begun as the
key goes down is heard whole. Standby audio stays in a ring in memory: it is
never decoded unless a key is pressed, and never written anywhere.
"""
import json
import logging
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from lector.features.voice import audio_frontend, capture, command_grammar, model_identity, wake

log = logging.getLogger(__name__)

# What `status()["error"]` says, shown in the voice box and the mic pill's
# tooltip. Written for the reader: the library's own text and the model path
# go to the log, never to the screen.
MODEL_MISSING = "No speech model installed."
MODEL_WRONG = "The installed speech model isn't the one Lector needs."
MODEL_FAILED = "The speech model couldn't be loaded."
MIC_FAILED = "Couldn't open the microphone. Check that one is connected and that Lector may use it."

# Vosk's English models are 16 kHz mono; feeding one anything else quietly
# degrades recognition rather than erroring, so the rate is fixed here rather
# than taken from the device's default.
SAMPLE_RATE = 16000
CHANNELS = 1
# 50 ms of audio per callback. It was 125 ms; smaller blocks bring the release
# tail (`capture.RELEASE_TAIL_SECONDS`) and the pre-roll ring closer to the
# times they are meant to be, at 20 wake-ups a second for the worker.
BLOCK_SIZE = 800

# How much of the wake listener's recent audio is kept, so the command said
# straight after "Hey Lector" can be played into the command recognizer
# (`_consume_wake_chunk`). Vosk only closes the wake utterance after about a
# second of silence, so the command is often already over when the wake
# fires; this has to cover the phrase's end, the command and that second.
WAKE_REPLAY_SECONDS = 8.0

# The phrases the recognizer may return until a screen sets its own (see
# `set_vocabulary`): the reading grammar with no document open. Derived from
# the grammar rather than listed here, so the two can never drift apart.
DEFAULT_VOCABULARY = command_grammar.grammar_phrases()

# How much of one push-to-talk hold or command window is kept for the markup
# pass (`_markup_pass`), which decodes it a second time. Commands are a few
# seconds long; this only bounds memory (~32 KB a second) if a key is held.
MAX_SESSION_AUDIO_SECONDS = 30
_MAX_SESSION_AUDIO_BYTES = MAX_SESSION_AUDIO_SECONDS * SAMPLE_RATE * 2

# How long a key press waits for an overlapping release to close its session
# (`_wait_for_release`): the tail is cut at once, so this only bounds a worker
# that is slow to stop (`_end_session` joins it for up to two seconds).
RELEASE_WAIT_SECONDS = 3.0

# Vosk's convention for "anything not in the grammar" — without it, unknown
# speech is force-fitted onto the nearest listed word, which would make every
# stray cough look like a command.
UNKNOWN_TOKEN = "[unk]"

# How many of Vosk's n-best hypotheses to ask for on a command-capable
# recognizer (push-to-talk and the post-wake command window — the idle wake
# recognizer never needs this, it only ever checks for one phrase). Milestone
# 8.3's clarification loop checks these against the grammar before a
# misheard top guess falls back to "did you mean": a small fixed vocabulary
# rarely has more than a couple of plausible confusions, so asking for more
# than a handful buys nothing.
COMMAND_ALTERNATIVES = 5

# How much trailing silence, once the post-wake command window has heard
# speech, closes that window early rather than waiting out the rest of
# `wake.COMMAND_WINDOW_SECONDS`. Complements the window's two other closures
# (a completed Vosk utterance, and the fixed deadline): this one catches
# speech that trails off without Vosk ever considering it grammatically
# complete, which would otherwise sit open for the rest of the window.
ENDPOINT_TRAILING_SILENCE_SECONDS = 0.6

# .../<repo>/src/lector/features/voice/engine.py -> .../<repo>/assets
ASSETS_DIR = Path(__file__).resolve().parents[4] / "assets"
MODEL_DIR = ASSETS_DIR / model_identity.LGRAPH.folder

# A loaded `vosk.Model` is read-only graph data that Vosk's own examples
# build once and hand to many `KaldiRecognizer`s — sharing one is the
# supported usage, not a workaround. The app only ever builds one
# `VoiceEngine` (`api.py`), so this cache is invisible there, but the test
# suite builds a fresh `VoiceEngine` per test, and without sharing, each one
# loaded its own full copy of the model into memory. That was affordable
# with the small model (~68 MB unpacked); with Milestone 8.12's larger
# lgraph model (~205 MB unpacked, ~1 GB+ resident once loaded), a full test
# run's worth of unshared loads compounds into swapping severe enough to
# starve the OS of memory for stack growth — surfacing as a native stack
# overflow crash rather than an ordinary `MemoryError`, and hanging the
# machine well before that. Keyed by resolved model directory so an
# `_ensure_model()` failure test pointed at a scratch directory never
# collides with the real model's cache entry.
_MODEL_CACHE: dict[str, "vosk.Model"] = {}
_MODEL_CACHE_LOCK = threading.Lock()

# What the microphone is currently listening for. Only one mode can hold the
# device, so this is a single value rather than a set of flags.
MODE_IDLE = "idle"            # no session (the mic may be open in standby)
MODE_PUSH_TO_TALK = "push_to_talk"  # a key is being held
MODE_WAKE = "wake"            # open, but only listening for the wake phrase
MODE_COMMAND = "command"      # woken; listening for the command that follows


class VoiceEngine:
    """Push-to-talk speech recognition over a fixed vocabulary.

    Lifecycle: `start_listening()` opens the microphone and begins feeding
    audio to the recognizer on a worker thread; `stop_listening()` closes it
    and returns the final recognized phrase. Callers subscribe to results
    with `subscribe()` instead of polling, which is what lets wake-phrase
    listening — where nobody is holding a key to have a return value handed
    back to — push its results through the same channel.
    """

    def __init__(self, vocabulary: list[str] | None = None, model_dir: Path | None = None,
                 model: model_identity.ModelSpec | None = None):
        """`model` is the pinned model the folder must hold (the app's,
        `model_identity.LGRAPH`, unless given); the developer tools pass
        another to measure it through this same path."""
        self._vocabulary = list(vocabulary) if vocabulary else list(DEFAULT_VOCABULARY)
        self._model_spec = model or model_identity.LGRAPH
        # The markup pass's grammar (`command_grammar.markup_grammar`), or
        # None when no page is on screen to highlight on.
        self._markup_vocabulary: list[str] | None = None
        # This session's raw audio, for the markup pass to decode again, and
        # whether the command pass heard anything outside its grammar
        # (`[unk]`), which is what says more followed a fixed command.
        self._session_audio = bytearray()
        self._heard_unknown = False
        self._model_dir = Path(model_dir) if model_dir else MODEL_DIR
        self._model = None
        self._load_error: str | None = None
        self._recognizer = None
        self._mic = capture.Microphone(SAMPLE_RATE, BLOCK_SIZE, CHANNELS)
        # Whether the bridge wants the microphone kept open between sessions
        # (`set_standby`): push-to-talk on and a Lector window in front.
        self._standby = False
        # Set while `stop_listening` waits out the release tail, so a second
        # release in that time does not end the session twice.
        self._stopping = False
        # Set by a key press that arrives during that tail, to end it there:
        # the new hold starts now rather than being swallowed by the old one.
        self._tail_cut = threading.Event()
        # How long a push-to-talk hold keeps capturing after release. An
        # attribute so the developer tools can set it to 0 for recordings
        # that already carry their tail.
        self._release_tail_seconds = capture.RELEASE_TAIL_SECONDS
        # The wake listener's recent audio, for the command said straight
        # after the phrase. Worker thread only. See `_consume_wake_chunk`.
        self._wake_history = capture.AudioHistory(SAMPLE_RATE, WAKE_REPLAY_SECONDS)
        # The last partial shown, so an unchanged one is not sent again.
        # Worker thread only.
        self._last_partial = ""
        self._audio: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._listening = False
        self._mode = MODE_IDLE
        # Whether the *caller* has asked for wake listening, as opposed to
        # whether it happens to be running right now. Push-to-talk borrows
        # the microphone and this is what tells `stop_listening` to hand it
        # back rather than leaving the reader's hands-free mode silently off.
        self._wake_requested = False
        # When the post-wake command window closes. Only meaningful in
        # MODE_COMMAND; read and written on the worker thread.
        self._command_deadline = 0.0
        # VAD-based trailing-silence endpointing for MODE_COMMAND — see
        # `_check_command_endpoint`. Both only meaningful in that mode; read
        # and written on the worker thread.
        self._command_heard_speech = False
        self._command_silence_since: float | None = None
        # Voice-activity detection for the post-wake command window's
        # endpointing. Reads a copy of each chunk; never changes what the
        # recognizer hears. One instance per engine rather than per session:
        # its own `reset()` clears session-specific state (`_begin_session`).
        self._frontend = audio_frontend.AudioFrontend()
        self._lock = threading.Lock()
        # Signalled (under `_lock`) when a release has ended its session, for
        # a key press that arrived during its tail and waits to begin.
        self._stop_done = threading.Condition(self._lock)
        # Whether a VAD failure was already logged (`_speech_in`).
        self._logged_vad_failure = False
        # Guards the model load specifically. Separate from `_lock` (which
        # guards listening state) because a warm-up can hold it for seconds
        # and must not block a status check that only wants to know whether
        # a model exists on disk.
        self._model_lock = threading.Lock()
        self._warming = False
        self._subscribers: list = []
        # Utterances Vosk finished decoding *before* the key was released.
        # `Result()` consumes them, so `FinalResult()` at stop time only ever
        # returns whatever is still in flight — without keeping these, a
        # phrase that Vosk considered complete mid-hold would be silently
        # dropped from the result handed back to the caller.
        self._utterances: list[str] = []
        # The n-best alternatives (`COMMAND_ALTERNATIVES`) attached to the
        # most recent non-empty Result()/FinalResult(), for the final event's
        # clarification check. "Most recent" rather than accumulated across
        # every utterance: a multi-utterance push-to-talk hold has no single
        # coherent n-best list spanning all of them, so only the last
        # completed utterance's alternatives are worth offering.
        self._pending_alternatives: list[str] = []

    # ---------------------------------------------------------------- #
    # Subscription                                                       #
    # ---------------------------------------------------------------- #

    def subscribe(self, callback) -> None:
        """Register `callback(result: dict)` for every recognition result.

        `result` is `{"text": str, "final": bool, "wake": bool}` — partial
        results stream while the key is held (or while a post-wake command
        window is open), and exactly one final result is emitted when it
        ends. `wake` is True on exactly one payload per wake: the moment the
        phrase is heard, before any command has been spoken, so the UI can
        show that Lector is listening without waiting for words.

        Callbacks run on the engine's worker thread, so anything touching the
        UI must marshal to its own thread itself.
        """
        self._subscribers.append(callback)

    def _emit(
        self, text: str, final: bool, wake: bool = False, alternatives: list[str] | None = None
    ) -> None:
        # `alternatives` is only ever meaningful on a final result — partials
        # are still being revised and are not worth running through the
        # clarification check — but it is always present as a list so
        # subscribers can read it unconditionally rather than null-checking.
        payload = {"text": text, "final": final, "wake": wake, "alternatives": alternatives or []}
        for callback in list(self._subscribers):
            try:
                callback(payload)
            except Exception:
                # A broken subscriber must not take the microphone down with
                # it; voice is an accelerator, not the app's only input path.
                # Logged without the payload: it is what the reader said.
                log.exception("A voice result subscriber failed")

    # ---------------------------------------------------------------- #
    # Model                                                              #
    # ---------------------------------------------------------------- #

    def _model_is_installed(self) -> bool:
        """Whether there is a model on disk to load — the cheap half of "is
        voice available".

        Split out from the load itself because the two cost wildly different
        amounts: this is a few stats, while `_ensure_model` is seconds of
        work. `status()` needs an answer on a bridge thread and can only
        afford this half (see `warm_up`).

        "A model" means *Lector's* model (`model_identity`): any other Vosk
        model is reported as the wrong one rather than loaded, because
        recognition with it is measurably worse and nothing would say why.
        """
        if self._model is not None:
            return True
        if self._load_error is not None:
            return False
        try:
            found = model_identity.check(self._model_dir, self._model_spec)
        except OSError:
            # There, but unreadable (permissions): not the same as missing.
            log.exception("Could not look for the speech model")
            self._load_error = MODEL_FAILED
            return False
        if found == model_identity.MISSING:
            log.warning(
                "No speech model at %s. Run: python scripts/fetch_vosk_model.py", self._model_dir
            )
            self._load_error = MODEL_MISSING
            return False
        if found == model_identity.WRONG:
            log.warning(
                "The speech model at %s is not %s (it says: %r). "
                "Run: python scripts/fetch_vosk_model.py --force",
                self._model_dir, self._model_spec.name, model_identity.describe(self._model_dir),
            )
            self._load_error = MODEL_WRONG
            return False
        return True

    def _ensure_model(self) -> bool:
        """Load the Vosk model on first use. Returns False (and records why)
        if it cannot be loaded, rather than raising.

        Takes `_model_lock` so a warm-up already in flight is waited on
        rather than raced: building a second `vosk.Model` would cost another
        several hundred MB and several seconds for a result that is thrown
        away. The model itself is then fetched from (or added to)
        `_MODEL_CACHE` rather than always constructed fresh — see that
        cache's module-level comment for why.
        """
        with self._model_lock:
            if self._model is not None:
                return True
            if not self._model_is_installed():
                return False
            try:
                key = str(self._model_dir.resolve())
                import vosk

                vosk.SetLogLevel(-1)  # Vosk logs decoding chatter to stderr by default.
                with _MODEL_CACHE_LOCK:
                    model = _MODEL_CACHE.get(key)
                    if model is None:
                        model = vosk.Model(str(self._model_dir))
                        _MODEL_CACHE[key] = model
                self._model = model
            except Exception:
                log.exception("Could not load the speech model")
                self._load_error = MODEL_FAILED
                return False
            return True

    def warm_up(self) -> None:
        """Start loading the model on a background thread. Returns at once.

        Loading takes roughly three seconds. It used to happen inside the
        first `status()` call, which is made from every page that shows the
        mic indicator — and a bridge call that blocks for seconds is a
        seconds-long window in which the reader can navigate to another page.
        When they do, the JS callback pywebview is holding to deliver the
        return value dies with the old document, and pywebview's worker
        thread raises an unhandled `JavascriptException` against a callback
        that "is not a function". Doing the load here instead means the
        bridge call returns immediately and the load overlaps whatever the
        reader does next.

        Safe to call more than once; a load already finished or in flight is
        left alone.
        """
        with self._model_lock:
            if self._model is not None or self._load_error is not None or self._warming:
                return
            self._warming = True

        def load() -> None:
            try:
                _warm_audio()
                self._ensure_model()
            finally:
                self._warming = False

        threading.Thread(target=load, name="voice-model-warmup", daemon=True).start()

    def _new_recognizer(self, vocabulary: list[str] | None = None, alternatives: int = 0):
        """A recognizer pinned to `vocabulary`, defaulting to the command one.

        The `vocabulary` argument exists for wake listening, which pins a
        recognizer to `wake.WAKE_GRAMMAR` instead — a separate, far smaller
        word list that must not disturb the command vocabulary the next
        push-to-talk hold will use. `alternatives`, when non-zero, asks Vosk
        for that many n-best hypotheses instead of just its top guess —
        callers building a command-capable recognizer pass
        `COMMAND_ALTERNATIVES`; the wake recognizer, which only ever checks
        for one phrase, leaves it at 0. That same `vocabulary` check is also
        what turns per-word confidence on (see `SetWords` below) only for
        the wake recognizer, which is the one caller that reads it.

        `self._vocabulary` being `None` (set via `set_vocabulary(None)`,
        Milestone 8.8's dictation mode) means open-vocabulary: no grammar
        argument is passed to `KaldiRecognizer` at all, which is what lets
        Vosk return arbitrary dictated text instead of only ever the closed
        set `command_grammar.VOCABULARY` and its kin allow. `vocabulary`
        (the explicit wake-listening argument) is never `None` in practice —
        only the default, viewport/context-driven vocabulary is ever set to
        it.
        """
        import vosk

        words = self._vocabulary if vocabulary is None else vocabulary
        if words is None:
            recognizer = vosk.KaldiRecognizer(self._model, SAMPLE_RATE)
        else:
            grammar = json.dumps(list(words) + [UNKNOWN_TOKEN])
            recognizer = vosk.KaldiRecognizer(self._model, SAMPLE_RATE, grammar)
        # Per-word confidence is only meaningful (and only checked) for the
        # wake recognizer — see `wake.wake_phrase_confidence` and
        # `_consume_wake_chunk` — so it stays off everywhere else rather than
        # paying for output no caller reads.
        recognizer.SetWords(vocabulary == wake.WAKE_GRAMMAR)
        if alternatives:
            recognizer.SetMaxAlternatives(alternatives)
        return recognizer

    def set_vocabulary(self, vocabulary: list[str] | None) -> None:
        """Swap the recognizer's grammar: the whole phrases it may return
        (`router.grammar_for`). Takes effect on the next `start_listening()`,
        or on the next wake.

        `None` means open vocabulary — no grammar constraint at all — which
        Milestone 8.8's dictation mode uses so free-text search queries are
        not limited to a closed list the way every other context is.
        """
        self._vocabulary = None if vocabulary is None else list(vocabulary)

    def set_markup_vocabulary(self, vocabulary: list[str] | None) -> None:
        """The grammar for the markup pass (`command_grammar.markup_grammar`:
        the triggers, "in <colour>", and the visible page's words), or None
        when there is no page to mark up. See `_markup_pass`."""
        self._markup_vocabulary = None if vocabulary is None else list(vocabulary)

    # ---------------------------------------------------------------- #
    # Status                                                             #
    # ---------------------------------------------------------------- #

    def status(self) -> dict:
        """What the UI's mic indicator needs: is voice usable, and if not, why.

        Deliberately does *not* force the model to load — see `warm_up` for
        why a slow answer here is worse than a provisional one. It reports
        whether a model is installed, plus `loading` while the background
        load is still running, so a caller that wants a settled answer can
        ask again instead of committing to "ready" or "unavailable" on the
        strength of a half-finished one.
        """
        installed = self._model_is_installed()
        return {
            "available": installed,
            "listening": self._listening,
            "error": self._load_error,
            "loading": installed and self._model is None,
            # Idle wake listening is deliberately reported separately from
            # `listening`: the microphone is open in both, but only one of
            # them is capturing something the reader meant as a command, and
            # an indicator that cannot tell them apart would either cry wolf
            # or hide an open microphone.
            "wake_listening": self._mode in (MODE_WAKE, MODE_COMMAND),
            "wake_requested": self._wake_requested,
            # Whether the capture device is open at all, for any reason:
            # what Windows' microphone-in-use indicator shows.
            "microphone_open": self._mic.is_open,
        }

    # ---------------------------------------------------------------- #
    # Push-to-talk                                                       #
    # ---------------------------------------------------------------- #

    def start_listening(self) -> dict:
        """Open the microphone and begin recognizing. Idempotent: holding the
        key already produces repeat keydown events, so a second call while
        listening is a no-op rather than a second stream.

        Takes the microphone over from idle wake listening if that is what
        currently holds it; `stop_listening` hands it back. A reader with
        both activation modes on can reach for the key mid-sentence without
        having to think about which one is in charge.
        """
        with self._lock:
            self._wait_for_release()
            if self._listening:
                return self.status()
            if self._mode != MODE_IDLE:
                self._end_session()
            if not self._ensure_model():
                return self.status()
            started = self._begin_session(
                MODE_PUSH_TO_TALK, lambda: self._new_recognizer(alternatives=COMMAND_ALTERNATIVES),
                pre_roll=True,
            )
            if started is not None:
                return started
            self._listening = True
        return self.status()

    def _wait_for_release(self) -> None:
        """A key pressed while the previous release is still capturing its
        tail: end the tail now and wait for that session to close, so this
        press starts a hold of its own. Without it, the press found the old
        hold still listening, did nothing, and was then ended by the release
        it overlapped. Assumes `_lock` is held; waiting releases it.

        Relies on the release reaching Python before the press, which the
        page's own ordering (keyup before the next keydown, tens of ms apart
        at the least) gives in practice.
        """
        if not self._stopping:
            return
        self._tail_cut.set()
        deadline = time.monotonic() + RELEASE_WAIT_SECONDS
        while self._stopping:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning("A release did not finish in time; starting the next hold anyway")
                return
            self._stop_done.wait(remaining)

    def _begin_session(self, mode: str, make_recognizer, pre_roll: bool = False) -> dict | None:
        """Route the microphone to a new session queue (opening it if it is
        not already open) and start the worker. Returns None on success, or
        a status dict describing the failure.

        Assumes `_lock` is held and the model is loaded. With `pre_roll`, the
        session starts with the audio the open microphone already holds
        (`capture.PRE_ROLL_SECONDS`), which is only there if it was open
        before this call (standby, or wake listening). The recognizer is
        built after the microphone is running, so capture is not waiting on
        it: blocks queue up meanwhile, and the worker that drains them starts
        last. `make_recognizer` is a callable so wake and command modes can
        differ in nothing but it.
        """
        try:
            self._utterances = []
            self._pending_alternatives = []
            self._session_audio = bytearray()
            self._heard_unknown = False
            self._last_partial = ""
            self._wake_history.clear()
            self._audio = queue.Queue()
            self._frontend.reset()
            self._mic.attach(self._audio, pre_roll=pre_roll)
            self._mic.open()
            self._recognizer = make_recognizer()
        except Exception:
            log.exception("Could not open the microphone")
            self._load_error = MIC_FAILED
            self._mic.close()
            self._mode = MODE_IDLE
            return {"available": False, "listening": False, "error": self._load_error}

        self._mode = mode
        # The worker is handed its own session's queue: one that outlives a
        # join timeout then reads only the sentinel left for it, never the
        # next session's audio.
        self._worker = threading.Thread(target=self._consume, args=(self._audio,), daemon=True)
        self._worker.start()
        return None

    def _end_session(self) -> None:
        """Stop routing audio to the session and stop the worker, whatever
        mode it was in. Leaves the microphone open: the caller decides, with
        `_sync_microphone`, whether anything still needs it.

        Assumes `_lock` is held. Leaves `_recognizer` in place: push-to-talk
        still needs it afterwards to ask for the final result.
        """
        if self._mode in (MODE_PUSH_TO_TALK, MODE_COMMAND):
            # Its audio was a command: the next hold's pre-roll starts after it.
            self._mic.mark_spent()
        self._listening = False
        self._mode = MODE_IDLE
        self._mic.detach()
        # Unblock the worker's queue wait so it can finish and exit.
        self._audio.put(None)
        if self._worker is not None:
            self._worker.join(timeout=2.0)
            self._worker = None

    def _sync_microphone(self) -> None:
        """Open or close the microphone to match what is wanted of it: open
        for a session or for standby, closed otherwise. Assumes `_lock` is
        held.

        A standby open that fails is logged, not reported: nothing was asked
        of voice yet, and a key press will try again and say why it could
        not, through the usual `MIC_FAILED`.
        """
        wanted = self._mode != MODE_IDLE or (self._standby and self._model_is_installed())
        if not wanted:
            self._mic.close()
            return
        if self._mic.is_open:
            return
        try:
            self._mic.open()
        except Exception:
            log.warning("Could not open the microphone for standby", exc_info=True)

    def set_standby(self, wanted: bool) -> dict:
        """Keep the microphone open between holds (or stop keeping it open).

        The bridge sets this while push-to-talk is on *and* a Lector window
        is in front, and clears it on blur, minimise, and when push-to-talk
        is turned off. While it is set, the open microphone fills only the
        in-memory pre-roll ring (`capture.Microphone`): nothing is decoded
        until a key is pressed, and nothing is stored. Windows shows the
        microphone as in use for as long as it is open.
        """
        with self._lock:
            self._standby = bool(wanted)
            self._sync_microphone()
        return self.status()

    def stop_listening(self) -> dict:
        """Close the session and return the final recognized phrase.

        Push-to-talk keeps capturing for `capture.RELEASE_TAIL_SECONDS` after
        the call first, because the last syllable is still sounding when the
        key comes up. Returns `{"text": str, "final": True, ...}`; `text` is
        empty when nothing intelligible was said, which callers should treat
        as "no command" rather than as an error.
        """
        with self._lock:
            if not self._listening or self._stopping:
                return {"text": "", "final": True, "available": self._model is not None,
                        "listening": False, "error": self._load_error}
            self._stopping = True
            self._tail_cut.clear()
            tail = self._release_tail_seconds if self._mode == MODE_PUSH_TO_TALK else 0.0
        try:
            # Outside the lock: the worker keeps decoding meanwhile, and a
            # focus change must not wait behind the tail. A key pressed again
            # meanwhile cuts it short (`start_listening`).
            self._mic.wait_for_tail(tail, cut=self._tail_cut)
        finally:
            with self._lock:
                self._stopping = False
                self._end_session()
                # Taken under the lock: from here a new hold may begin, and
                # it resets these fields for itself.
                session = self._take_session()
                self._stop_done.notify_all()

        text, alternatives = self._finish_session(session)
        self._emit(text, final=True, alternatives=alternatives)
        # Hand the microphone back to idle wake listening if that is what the
        # reader asked for; push-to-talk only ever borrowed it.
        if self._wake_requested:
            self.start_wake_listening()
        # Then close it if nothing wants it any more. Only now, so a hand-back
        # to wake listening never closes and reopens the device in between.
        with self._lock:
            self._sync_microphone()
        return {"text": text, "final": True, "available": True,
                "listening": False, "error": None}

    # ---------------------------------------------------------------- #
    # Wake phrase                                                        #
    # ---------------------------------------------------------------- #

    def start_wake_listening(self) -> dict:
        """Hold the microphone open against the wake-phrase grammar.

        Idempotent, and safe to call when voice is unavailable — a missing
        model reports itself through `status()` exactly as it does for
        push-to-talk, because `docs/PRD.md` requires the app to keep working
        without voice at all.

        Deliberately does not fight push-to-talk for the device: if a key is
        being held right now, the request is remembered and honoured when
        that hold ends.
        """
        with self._lock:
            self._wake_requested = True
            if self._mode in (MODE_WAKE, MODE_COMMAND) or self._listening:
                return self.status()
            if not self._ensure_model():
                return self.status()
            failed = self._begin_session(
                MODE_WAKE, lambda: self._new_recognizer(wake.WAKE_GRAMMAR)
            )
            if failed is not None:
                return failed
        return self.status()

    def stop_wake_listening(self) -> dict:
        """Close the idle microphone and stop honouring wake requests.

        Called when the reader turns the wake phrase off in Settings, and on
        shutdown. Leaves push-to-talk alone: it is a separate activation
        mode, and turning one off must not take the other with it.
        """
        with self._lock:
            self._wake_requested = False
            if self._mode in (MODE_WAKE, MODE_COMMAND):
                self._end_session()
                self._recognizer = None
            self._sync_microphone()
        return self.status()

    def shutdown(self) -> None:
        """Release the microphone on app exit.

        Standby and wake listening are stopped *first* so that the flag
        telling `stop_listening` to hand the microphone back is already
        cleared — otherwise closing the app mid-hold would reopen the device
        on the way out.
        """
        with self._lock:
            self._standby = False
        self.stop_wake_listening()
        if self._listening:
            self.stop_listening()
        with self._lock:
            self._mic.close()

    # ---------------------------------------------------------------- #
    # Internals                                                          #
    # ---------------------------------------------------------------- #

    def _capture_alternatives(self, text: str, alternatives: list[str]) -> None:
        """Remember `alternatives` as the pending set for the next final
        event, but only when `text` is non-empty.

        An empty `Result()`/`FinalResult()` (silence, or a call made with
        nothing new to decode) carries no alternatives worth keeping, and
        overwriting `_pending_alternatives` with an empty list here would
        erase a real utterance's n-best list the moment `_finish_command_window`
        or `stop_listening` makes its own, usually-empty, trailing call.
        """
        if text:
            self._pending_alternatives = alternatives

    def _take_session(self) -> "_Session":
        """Everything a finished push-to-talk hold left behind, handed over
        and cleared on the engine. Assumes `_lock` is held and the worker has
        stopped (`_end_session`)."""
        session = _Session(
            recognizer=self._recognizer,
            utterances=self._utterances,
            alternatives=self._pending_alternatives,
            audio=bytes(self._session_audio),
            heard_unknown=self._heard_unknown,
        )
        self._recognizer = None
        self._utterances = []
        self._pending_alternatives = []
        self._session_audio = bytearray()
        self._heard_unknown = False
        return session

    def _finish_session(self, session: "_Session") -> tuple[str, list[str]]:
        """The final phrase of a taken session: the utterances Vosk already
        closed, plus whatever it was still decoding at the release, in the
        order they were spoken, then the markup pass. Touches no session
        state on the engine, so a hold that began since is unaffected."""
        tail, alternatives, heard_unknown = "", session.alternatives, session.heard_unknown
        if session.recognizer is not None:
            try:
                raw = session.recognizer.FinalResult()
                heard_unknown |= _top_has_unknown(raw)
                tail, tail_alternatives = _parse_result(raw)
                if tail:
                    alternatives = tail_alternatives
            except (ValueError, AttributeError):
                tail = ""
        text = " ".join(p for p in (*session.utterances, tail) if p)
        return self._markup_pass(text, alternatives, session.audio, heard_unknown)

    def _markup_pass(self, text: str, alternatives: list[str], audio: bytes | None = None,
                     heard_unknown: bool | None = None) -> tuple[str, list[str]]:
        """Decode this session's audio again with the page's words, when the
        command grammar heard a markup trigger ("highlight <words>").

        The command grammar holds only commands (`router.grammar_for`), so the
        words after a trigger come back from it as `[unk]`. Rather than add
        every visible word to every command grammar (which let Vosk assemble
        any sequence of hundreds of words, and it did), the same audio is
        decoded a second time against `markup_grammar`: triggers, colours,
        the fixed commands that start like a trigger, and the page's words.
        The reader says it once; only markup commands pay for the second
        decode.

        Runs when the result opens with a trigger, or is a fixed command that
        starts like one ("highlight mode") with unknown words heard too:
        "highlight modern industry" can come back from the command grammar as
        "highlight mode [unk]". The second pass's answer is only taken if it
        is still a command; anything else keeps the first pass's.

        `audio` and `heard_unknown` are the session's, taken by the caller
        (`_finish_session`); when not given they are taken from the engine,
        as the command window does on the worker thread.
        """
        if audio is None:
            audio, self._session_audio = bytes(self._session_audio), bytearray()
        if heard_unknown is None:
            heard_unknown, self._heard_unknown = self._heard_unknown, False
        vocabulary = self._markup_vocabulary  # read once: a bridge thread may clear it
        if vocabulary is None or not audio:
            return text, alternatives
        if not (command_grammar.opens_markup(text)
                or (heard_unknown and command_grammar.starts_like_markup(text))):
            return text, alternatives
        try:
            recognizer = self._new_recognizer(vocabulary, alternatives=COMMAND_ALTERNATIVES)
            heard, heard_alternatives = _decode_all(recognizer, audio)
        except Exception:
            log.warning("The markup pass could not decode the audio", exc_info=True)
            return text, alternatives
        if command_grammar.opens_markup(heard) or command_grammar.parse(heard) is not None:
            return heard, heard_alternatives
        return text, alternatives

    def _speech_in(self, chunk: bytes) -> bool:
        """The VAD's answer for one chunk; a VAD failure counts as silence
        rather than costing the recognizer the chunk (it is logged once)."""
        try:
            return self._frontend.is_speech(chunk)
        except Exception:
            if not self._logged_vad_failure:
                self._logged_vad_failure = True
                log.warning("Voice activity detection failed", exc_info=True)
            return False

    def _consume(self, audio: queue.Queue | None = None) -> None:
        """Feed queued audio to the recognizer, emitting results as they firm
        up. Runs until a session ends and queues the sentinel on `audio`
        (this session's queue; the current one if not given).

        One loop serves every mode because the audio handling is identical in
        all of them; only what a decoded phrase *means* differs, and that is
        the two branches below.
        """
        audio = self._audio if audio is None else audio
        logged_failure = False
        while True:
            chunk = audio.get()
            if chunk is None:
                return
            recognizer = self._recognizer
            if recognizer is None:
                return
            try:
                # `chunk` reaches Vosk exactly as captured: no gain, no noise
                # suppression (see `audio_frontend`'s docstring for why).
                if self._mode == MODE_WAKE:
                    self._last_partial = ""
                    self._consume_wake_chunk(recognizer, chunk)
                    continue
                self._consume_command_chunk(recognizer, chunk)
            except Exception:
                # A malformed frame is not worth ending the listening session
                # over; the next chunk usually decodes fine. Logged once per
                # session: this loop runs eight times a second.
                if not logged_failure:
                    logged_failure = True
                    log.warning("Could not decode an audio chunk", exc_info=True)
                continue

    def _consume_command_chunk(self, recognizer, chunk: bytes) -> None:
        """One chunk of a push-to-talk hold or a post-wake command window."""
        if len(self._session_audio) < _MAX_SESSION_AUDIO_BYTES:
            self._session_audio += chunk
        # VAD runs on its own copy, and only here: the command window is the
        # one mode that ends on silence. Push-to-talk ends on key release,
        # wake listening on Vosk's utterance boundary.
        if self._mode == MODE_COMMAND and (
            self._check_command_endpoint(self._speech_in(chunk))
            or time.monotonic() > self._command_deadline
        ):
            # Either the reader fell silent after speaking (VAD endpointing)
            # or nothing (more) was said in the window the wake opened (the
            # fixed deadline). Close it out as a final result so the UI
            # settles back to idle instead of implying an open microphone
            # that is no longer listening for a command.
            self._finish_command_window(recognizer)
            self._last_partial = ""
            return
        if recognizer.AcceptWaveform(chunk):
            raw = recognizer.Result()
            self._heard_unknown |= _top_has_unknown(raw)
            text, alternatives = _parse_result(raw)
            self._capture_alternatives(text, alternatives)
            if text:
                self._utterances.append(text)
                # Still not `final` under push-to-talk: the key is held, so
                # the reader may keep speaking. The phrase is shown as it
                # firms up and only counts as the command on release.
                self._emit(" ".join(self._utterances), final=False)
            self._last_partial = ""
            if text and self._mode == MODE_COMMAND:
                # Nobody is holding a key to mark the end of a spoken command
                # here, so a completed utterance is the end of it — waiting
                # out the rest of the window would just delay acting on what
                # was already understood.
                self._finish_command_window(recognizer)
            return
        partial = _clean(json.loads(recognizer.PartialResult()).get("partial", ""))
        if partial and partial != self._last_partial:
            self._last_partial = partial
            self._emit(partial, final=False)

    def _check_command_endpoint(self, is_speech: bool) -> bool:
        """Whether trailing silence should close the command window early.

        Only counts silence *after* speech has been heard: silence before the
        reader has said anything yet is them not having started, not them
        having finished, so it must not trip the same closure. Once speech
        has been heard, `ENDPOINT_TRAILING_SILENCE_SECONDS` of continuous
        silence ends the window — this is what lets a short command close out
        well before the fixed `_command_deadline` if the reader trails off
        without Vosk itself considering the phrase complete.
        """
        now = time.monotonic()
        if is_speech:
            self._command_heard_speech = True
            self._command_silence_since = None
            return False
        if not self._command_heard_speech:
            return False
        if self._command_silence_since is None:
            self._command_silence_since = now
            return False
        return now - self._command_silence_since >= ENDPOINT_TRAILING_SILENCE_SECONDS

    def _consume_wake_chunk(self, recognizer, chunk) -> None:
        """Listen for the wake phrase in one chunk, and switch modes if it is
        there.

        Only *completed* utterances are checked, never partial ones. A
        partial is a hypothesis the decoder is still free to retract, so
        waking on one means waking on speech the recognizer itself may go on
        to disagree with — and a wake nobody asked for is the failure that
        makes an always-on microphone not worth having.

        The cost is that the phrase must be followed by a breath: Vosk closes
        an utterance on a pause, so "Hey Lector, next page" said flat out
        wakes only at the end of the whole sentence. That is the trade the
        panel's wording teaches around ("say the phrase first"), and it is
        the right way round — a beat of latency against a false wake.

        Nothing is emitted for speech that is *not* the phrase: an idle
        listener that narrated every stray sound back to the reader would be
        its own kind of privacy problem.

        Text adjacency is checked first and confidence second, not the other
        way round: `wake.wake_phrase_confidence` only has anything to say
        once `wake.contains_wake_phrase` has already found the pair, so
        computing it first would waste the work on every chunk that was
        never going to wake anything anyway.
        """
        self._wake_history.add(chunk)
        if not recognizer.AcceptWaveform(chunk):
            return
        data = json.loads(recognizer.Result())
        text = _clean(data.get("text", ""))
        if not wake.contains_wake_phrase(text):
            return
        words = data.get("result") or []
        confidence = wake.wake_phrase_confidence(words)
        if confidence is not None and confidence < wake.WAKE_WORD_CONFIDENCE_THRESHOLD:
            return
        replay = self._wake_history.since(wake.wake_phrase_end(words))

        self._utterances = []
        self._pending_alternatives = []
        self._session_audio = bytearray()
        self._heard_unknown = False
        self._last_partial = ""
        command_recognizer = self._new_recognizer(alternatives=COMMAND_ALTERNATIVES)
        self._recognizer = command_recognizer
        self._mode = MODE_COMMAND
        self._listening = True
        self._command_deadline = time.monotonic() + wake.COMMAND_WINDOW_SECONDS
        self._command_heard_speech = False
        self._command_silence_since = None
        self._emit("", final=False, wake=True)
        # What was said after the phrase while Vosk waited for the silence
        # that closes the wake utterance (about a second): without this, a
        # command said straight after "Hey Lector" lost its start, or all of
        # it. Fed in capture-sized blocks, the way the window hears live
        # audio, and stopped once the window has closed on it.
        step = BLOCK_SIZE * 2
        for start in range(0, len(replay), step):
            if self._mode != MODE_COMMAND or self._recognizer is not command_recognizer:
                break
            self._consume_command_chunk(command_recognizer, replay[start:start + step])


    def _finish_command_window(self, recognizer) -> None:
        """Emit whatever the post-wake window captured and return to idle.

        An empty phrase is emitted rather than swallowed: the reader saw the
        indicator light up when the wake fired, so they are owed an answer —
        "didn't catch that" — instead of an indicator that quietly goes dark.
        """
        try:
            raw = recognizer.FinalResult()
            self._heard_unknown |= _top_has_unknown(raw)
            tail, tail_alternatives = _parse_result(raw)
        except (ValueError, AttributeError):
            tail, tail_alternatives = "", []
        self._capture_alternatives(tail, tail_alternatives)
        text = " ".join(p for p in [*self._utterances, tail] if p)
        self._utterances = []
        self._listening = False
        self._mode = MODE_WAKE
        self._recognizer = self._new_recognizer(wake.WAKE_GRAMMAR)
        self._wake_history.clear()
        self._mic.mark_spent()
        alternatives, self._pending_alternatives = self._pending_alternatives, []
        text, alternatives = self._markup_pass(text, alternatives)
        self._emit(text, final=True, alternatives=alternatives)


@dataclass(frozen=True)
class _Session:
    """A finished push-to-talk hold, taken off the engine under its lock
    (`_take_session`) so it can be finished without the lock while the next
    hold begins."""

    recognizer: object
    utterances: list[str]
    alternatives: list[str]
    audio: bytes
    heard_unknown: bool


def _warm_audio() -> None:
    """Import the audio library, which starts PortAudio and enumerates the
    devices: 0.3-1.1 s measured on a laptop, which the first key press of a
    session used to pay. Failing here is not fatal; opening the microphone
    later will fail again and say so."""
    try:
        import sounddevice  # noqa: F401 - imported for its start-up side effect
    except Exception:
        log.warning("Could not start the audio library", exc_info=True)


def _clean(text: str) -> str:
    """Drop Vosk's unknown-word markers and collapse whitespace.

    `[unk]` is a decoding artifact, not something a caller should ever have to
    pattern-match against.
    """
    words = [w for w in (text or "").split() if w != UNKNOWN_TOKEN]
    return " ".join(words)


def _decode_all(recognizer, audio: bytes) -> tuple[str, list[str]]:
    """Every utterance in `audio`, joined, with the last one's alternatives.

    Fed in the capture's own block size so Vosk segments it the way it did
    live; an utterance it closes mid-stream is kept rather than lost to the
    next `Result()`, as `_utterances` does for live audio.
    """
    parts: list[str] = []
    alternatives: list[str] = []
    step = BLOCK_SIZE * 2
    for start in range(0, len(audio), step):
        if recognizer.AcceptWaveform(audio[start:start + step]):
            text, found = _parse_result(recognizer.Result())
            if text:
                parts.append(text)
                alternatives = found
    tail, found = _parse_result(recognizer.FinalResult())
    if tail:
        parts.append(tail)
        alternatives = found
    return " ".join(parts), alternatives


def _top_has_unknown(raw: str) -> bool:
    """Whether the best hypothesis in a `Result()`/`FinalResult()` payload
    held an `[unk]`: speech the grammar had no phrase for."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return False
    alternatives = data.get("alternatives")
    top = alternatives[0].get("text", "") if alternatives else data.get("text", "")
    return UNKNOWN_TOKEN in (top or "").split()


def _parse_result(raw: str) -> tuple[str, list[str]]:
    """Extract the primary text and any n-best alternatives from a
    `Result()`/`FinalResult()` payload.

    `SetMaxAlternatives` (see `COMMAND_ALTERNATIVES`) changes the JSON shape
    from `{"text": ...}` to `{"alternatives": [{"text": ..., "confidence":
    ...}, ...]}`, with the first entry the same best guess `"text"` would
    have held. The wake recognizer never enables alternatives, so both
    shapes have to be handled here rather than assuming one.
    """
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return "", []
    alternatives = data.get("alternatives")
    if alternatives:
        texts = [_clean(alt.get("text", "")) for alt in alternatives]
        primary, rest = texts[0], [t for t in texts[1:] if t]
        return primary, rest
    return _clean(data.get("text", "")), []
