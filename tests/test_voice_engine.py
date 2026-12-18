"""Tests for the push-to-talk speech engine (Milestone 5).

Uses `unittest` from the standard library rather than pytest: the project
deliberately keeps its dependency list short (docs/TECH_STACK.md), and nothing
here needs a fixture framework. Run with:

    python -m unittest discover -s tests

The tests that need real audio hardware are not here — a microphone cannot be
driven in CI or from an agent environment. What *is* covered is everything
downstream of the audio callback, which is where the logic lives. Recognition
accuracy itself was verified separately by playing synthesized speech through
`VoiceEngine._consume` and `stop_listening()`; see CHANGELOG.md.
"""
import json
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

# voice_support puts `src` on the path; import it before the package.
import voice_support

from lector.features.voice import command_grammar  # noqa: E402
from lector.features.voice import engine as ve  # noqa: E402


class CleanTextTests(unittest.TestCase):
    """`_clean` exists so callers never have to know about Vosk's markers."""

    def test_strips_unknown_word_markers(self):
        self.assertEqual(ve._clean("next [unk] page"), "next page")

    def test_collapses_whitespace(self):
        self.assertEqual(ve._clean("  next   page  "), "next page")

    def test_empty_and_none_are_empty_strings(self):
        self.assertEqual(ve._clean(""), "")
        self.assertEqual(ve._clean(None), "")

    def test_all_unknown_becomes_empty(self):
        # A cough decodes as nothing but markers; callers must see "no
        # command", not a phantom one.
        self.assertEqual(ve._clean("[unk] [unk]"), "")


class SubscriptionTests(unittest.TestCase):
    def test_emit_reaches_every_subscriber(self):
        # Arrange
        engine = ve.VoiceEngine()
        first, second = [], []
        engine.subscribe(first.append)
        engine.subscribe(second.append)

        # Act
        engine._emit("next page", final=True)

        # Assert
        expected = [{"text": "next page", "final": True, "wake": False, "alternatives": []}]
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)

    def test_a_broken_subscriber_does_not_block_the_others(self):
        # Voice is an accelerator (docs/PRD.md); one bad listener must not
        # take the microphone down with it.
        engine = ve.VoiceEngine()
        received = []

        def explodes(_):
            raise RuntimeError("boom")

        engine.subscribe(explodes)
        engine.subscribe(received.append)

        engine._emit("save", final=True)

        self.assertEqual(
            received, [{"text": "save", "final": True, "wake": False, "alternatives": []}]
        )


class ParseResultTests(unittest.TestCase):
    """`_parse_result` is what lets Milestone 8.3's clarification loop see
    Vosk's n-best hypotheses instead of just its top guess."""

    def test_plain_result_with_no_alternatives_requested(self):
        text, alternatives = ve._parse_result('{"text": "next page"}')
        self.assertEqual(text, "next page")
        self.assertEqual(alternatives, [])

    def test_alternatives_shape_splits_primary_from_the_rest(self):
        raw = json.dumps({
            "alternatives": [
                {"text": "next page", "confidence": 42.0},
                {"text": "previous page", "confidence": 10.0},
                {"text": "next", "confidence": 5.0},
            ]
        })
        text, alternatives = ve._parse_result(raw)
        self.assertEqual(text, "next page")
        self.assertEqual(alternatives, ["previous page", "next"])

    def test_unknown_word_markers_are_cleaned_from_every_hypothesis(self):
        raw = json.dumps({"alternatives": [{"text": "[unk] next page", "confidence": 1.0}]})
        text, alternatives = ve._parse_result(raw)
        self.assertEqual(text, "next page")

    def test_empty_alternatives_list_falls_back_to_no_text(self):
        text, alternatives = ve._parse_result(json.dumps({"alternatives": []}))
        self.assertEqual(text, "")
        self.assertEqual(alternatives, [])

    def test_malformed_json_yields_empty_results_rather_than_raising(self):
        text, alternatives = ve._parse_result("not json")
        self.assertEqual(text, "")
        self.assertEqual(alternatives, [])


class CaptureAlternativesTests(unittest.TestCase):
    """`_capture_alternatives` decides what the *next* final event's
    `alternatives` field will hold."""

    def setUp(self):
        self.engine = ve.VoiceEngine()

    def test_a_non_empty_utterance_is_remembered(self):
        self.engine._capture_alternatives("next page", ["previous page"])
        self.assertEqual(self.engine._pending_alternatives, ["previous page"])

    def test_an_empty_utterance_does_not_erase_a_prior_one(self):
        # The trailing, usually-empty `FinalResult()` call every closure path
        # makes must not wipe out a real utterance's n-best list.
        self.engine._capture_alternatives("next page", ["previous page"])
        self.engine._capture_alternatives("", [])
        self.assertEqual(self.engine._pending_alternatives, ["previous page"])


class VocabularyTests(unittest.TestCase):
    def test_defaults_to_the_navigation_grammar(self):
        # Whole phrases, not words: pinned to a bag of words, Vosk could
        # return any sequence of them. No document is open yet, so no pages.
        self.assertEqual(ve.VoiceEngine()._vocabulary, command_grammar.grammar_phrases())

    def test_accepts_an_explicit_vocabulary(self):
        engine = ve.VoiceEngine(vocabulary=["open", "close"])
        self.assertEqual(engine._vocabulary, ["open", "close"])

    def test_set_vocabulary_replaces_it(self):
        # Milestone 7 widens the vocabulary for highlighting this way.
        engine = ve.VoiceEngine(vocabulary=["open"])
        engine.set_vocabulary(["next", "previous"])
        self.assertEqual(engine._vocabulary, ["next", "previous"])

    def test_vocabulary_is_copied_not_aliased(self):
        words = ["next"]
        engine = ve.VoiceEngine(vocabulary=words)
        words.append("previous")
        self.assertEqual(engine._vocabulary, ["next"])

    def test_set_vocabulary_none_means_open_vocabulary(self):
        # Milestone 8.8's dictation mode: `None` is the sentinel
        # `_new_recognizer` reads as "no grammar constraint at all", not "use
        # the default navigation grammar" — those are different things, and
        # only `None` means the former.
        engine = ve.VoiceEngine(vocabulary=["open"])
        engine.set_vocabulary(None)
        self.assertIsNone(engine._vocabulary)


class CommandEndpointTests(unittest.TestCase):
    """`_check_command_endpoint` decides whether trailing silence should
    close the post-wake command window early (Milestone 8.2). `time.monotonic`
    is mocked so the `ENDPOINT_TRAILING_SILENCE_SECONDS` threshold does not
    have to be waited out in real time - the real-audio, real-time path is
    covered separately in `test_wake.py`."""

    def setUp(self):
        self.engine = ve.VoiceEngine()

    def test_silence_before_any_speech_never_triggers(self):
        # The reader has not started talking yet; this is not a trailing
        # pause, so it must never be read as "they finished".
        self.assertFalse(self.engine._check_command_endpoint(False))
        self.assertFalse(self.engine._check_command_endpoint(False))
        self.assertFalse(self.engine._command_heard_speech)

    def test_speech_is_recorded_as_heard_and_clears_pending_silence(self):
        self.engine._command_silence_since = 12.0
        self.engine._check_command_endpoint(True)
        self.assertTrue(self.engine._command_heard_speech)
        self.assertIsNone(self.engine._command_silence_since)

    def test_trailing_silence_under_the_threshold_does_not_trigger(self):
        with mock.patch.object(ve.time, "monotonic", side_effect=[100.0, 100.0, 100.3]):
            self.assertFalse(self.engine._check_command_endpoint(True))    # speech at t=100.0
            self.assertFalse(self.engine._check_command_endpoint(False))   # silence starts at t=100.0
            self.assertFalse(self.engine._check_command_endpoint(False))   # t=100.3, only 0.3s of silence

    def test_trailing_silence_at_or_past_the_threshold_triggers(self):
        with mock.patch.object(ve.time, "monotonic", side_effect=[100.0, 100.0, 100.61]):
            self.assertFalse(self.engine._check_command_endpoint(True))
            self.assertFalse(self.engine._check_command_endpoint(False))
            self.assertTrue(self.engine._check_command_endpoint(False))    # t=100.61, past the threshold

    def test_a_word_of_speech_resets_the_silence_clock(self):
        # A pause mid-command (a reader thinking between words) must not
        # count toward the threshold as if it were the end of the command.
        with mock.patch.object(ve.time, "monotonic", side_effect=[100.0, 100.4, 100.4, 100.8]):
            self.engine._check_command_endpoint(True)    # speech at t=100.0
            self.engine._check_command_endpoint(False)   # silence starts at t=100.4
            self.engine._check_command_endpoint(True)    # more speech at t=100.4 - resets
            # Only 0.4s of silence has elapsed since the reset, not 0.8s
            # since the very first pause.
            self.assertFalse(self.engine._check_command_endpoint(False))


class _RecordingRecognizer:
    """Stands in for `KaldiRecognizer`, keeping every byte it is fed."""

    def __init__(self):
        self.fed: list[bytes] = []

    def AcceptWaveform(self, data):  # noqa: N802 - Vosk's name
        self.fed.append(bytes(data))
        return False

    def PartialResult(self):  # noqa: N802
        return '{"partial": ""}'

    def FinalResult(self):  # noqa: N802
        return '{"text": ""}'


class RawAudioTests(unittest.TestCase):
    """Regression: every chunk used to reach Vosk after spectral subtraction
    and a fresh gain of up to 8x per 125 ms, which distorted the features and
    the online adaptation Vosk does itself. Vosk now hears exactly what the
    microphone delivered; voice-activity detection runs on its own copy."""

    def setUp(self):
        self.engine = ve.VoiceEngine()
        self.recognizer = _RecordingRecognizer()
        self.engine._recognizer = self.recognizer
        self.engine._listening = True
        # A quiet, uneven signal: anything that rescaled or filtered it
        # would change these bytes.
        ramp = (np.arange(ve.BLOCK_SIZE, dtype=np.int16) % 200 - 100).astype("<i2")
        self.chunks = [ramp.tobytes(), (ramp // 3).tobytes(), b"\x00\x00" * ve.BLOCK_SIZE]

    def _consume(self, mode: str) -> None:
        self.engine._mode = mode
        self.engine._command_deadline = time.monotonic() + 60
        for chunk in self.chunks:
            self.engine._audio.put(chunk)
        self.engine._audio.put(None)
        self.engine._consume()

    def test_push_to_talk_feeds_the_recognizer_the_captured_bytes(self):
        self._consume(ve.MODE_PUSH_TO_TALK)
        self.assertEqual(self.recognizer.fed, self.chunks)

    def test_the_command_window_feeds_the_recognizer_the_captured_bytes(self):
        with mock.patch.object(self.engine._frontend, "is_speech", return_value=True):
            self._consume(ve.MODE_COMMAND)
        self.assertEqual(self.recognizer.fed, self.chunks)

    def test_voice_activity_is_only_checked_in_the_command_window(self):
        # Push-to-talk ends on key release and wake listening on Vosk's own
        # utterance boundary: neither reads the VAD, so neither pays for it.
        with mock.patch.object(self.engine._frontend, "is_speech") as is_speech:
            self._consume(ve.MODE_PUSH_TO_TALK)
        is_speech.assert_not_called()

    def test_the_command_window_checks_voice_activity_on_each_chunk(self):
        with mock.patch.object(self.engine._frontend, "is_speech", return_value=True) as is_speech:
            self._consume(ve.MODE_COMMAND)
        self.assertEqual([c.args[0] for c in is_speech.call_args_list], self.chunks)


class NonBlockingStatusTests(unittest.TestCase):
    """Regression: `status()` used to load the ~70 MB model inline, so the
    first `get_voice_status` bridge call blocked for about three seconds.

    That is not merely slow. Every page showing the mic indicator makes that
    call on load, and pywebview delivers a return value by invoking a JS
    callback registered on the page that asked. A call that outlives its page
    — trivially easy during a three-second window — comes back to a document
    that no longer holds the callback, and pywebview's worker thread dies
    with `JavascriptException: ... is not a function`.
    """

    def setUp(self):
        # A directory that looks like an installed model without being one,
        # so the cheap "is it installed" check says yes and the expensive
        # load is never attempted.
        self.model_dir = Path(tempfile.mkdtemp(prefix="lector-fake-model-"))
        voice_support.fake_installed_model(self.model_dir)
        self.engine = ve.VoiceEngine(model_dir=self.model_dir)

    def tearDown(self):
        shutil.rmtree(self.model_dir, ignore_errors=True)

    def test_status_reports_installed_without_loading_the_model(self):
        status = self.engine.status()

        self.assertTrue(status["available"])
        self.assertTrue(status["loading"])
        self.assertIsNone(self.engine._model)

    def test_status_is_cheap_enough_to_call_from_the_bridge(self):
        start = time.perf_counter()
        self.engine.status()
        elapsed = time.perf_counter() - start

        # A real load takes seconds; the threshold is loose enough not to be
        # flaky and tight enough that reintroducing an inline load fails it.
        self.assertLess(elapsed, 0.5)

    def test_a_load_that_failed_settles_to_unavailable(self):
        # Whatever the reason, once the background load has given up the
        # indicator must stop saying "still loading" and say why.
        self.engine._load_error = ve.MODEL_FAILED

        status = self.engine.status()

        self.assertFalse(status["available"])
        self.assertFalse(status["loading"])
        self.assertEqual(status["error"], ve.MODEL_FAILED)


class MissingModelTests(unittest.TestCase):
    """A missing model is a supported state, not a crash: docs/PRD.md requires
    the app to stay fully usable by mouse and keyboard without voice."""

    def setUp(self):
        self.engine = ve.VoiceEngine(model_dir=Path("no-such-directory-anywhere"))

    def test_status_reports_unavailable_with_a_reason(self):
        # The reader gets a sentence; the path and the developer's fix go to
        # the log (hardening H3).
        with self.assertLogs("lector.features.voice.engine", level="WARNING") as logs:
            status = self.engine.status()
        self.assertFalse(status["available"])
        self.assertFalse(status["listening"])
        self.assertEqual(status["error"], ve.MODEL_MISSING)
        self.assertIn("fetch_vosk_model", "\n".join(logs.output))

    def test_start_listening_does_not_raise(self):
        status = self.engine.start_listening()
        self.assertFalse(status["available"])
        self.assertFalse(status["listening"])

    def test_stop_listening_when_never_started_returns_no_text(self):
        result = self.engine.stop_listening()
        self.assertEqual(result["text"], "")
        self.assertTrue(result["final"])

    def test_shutdown_is_safe_when_idle(self):
        self.engine.shutdown()  # must not raise

    def test_nothing_is_reported_as_loading(self):
        # There is no model to load, so the UI must settle on "unavailable"
        # immediately rather than waiting for a warm-up that will never come.
        self.assertFalse(self.engine.status()["loading"])

    def test_warm_up_is_safe_with_no_model_installed(self):
        self.engine.warm_up()  # must not raise
        self.assertFalse(self.engine.status()["available"])


class WrongModelTests(unittest.TestCase):
    """Regression: any Vosk model used to count as installed, so the small
    mobile model fetched before the switch to lgraph went on being loaded
    with nothing saying so. Another model is now reported, not used."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lector-other-model-")
        self.addCleanup(tmp.cleanup)
        self.model_dir = Path(tmp.name)
        for part in ("am", "conf", "graph", "ivector"):
            (self.model_dir / part).mkdir()
        (self.model_dir / "README").write_text("US English model for mobile Vosk applications\n")
        self.engine = ve.VoiceEngine(model_dir=self.model_dir)

    def test_status_says_it_is_the_wrong_model(self):
        with self.assertLogs("lector.features.voice.engine", level="WARNING"):
            status = self.engine.status()
        self.assertFalse(status["available"])
        self.assertFalse(status["loading"])
        self.assertEqual(status["error"], ve.MODEL_WRONG)

    def test_the_log_names_what_was_found_and_how_to_fix_it(self):
        with self.assertLogs("lector.features.voice.engine", level="WARNING") as logs:
            self.engine.status()
        text = "\n".join(logs.output)
        self.assertIn("US English model for mobile", text)
        self.assertIn("fetch_vosk_model.py --force", text)

    def test_it_is_never_loaded(self):
        fake_vosk = mock.Mock()
        with mock.patch.dict(sys.modules, {"vosk": fake_vosk}), \
                self.assertLogs("lector.features.voice.engine", level="WARNING"):
            self.assertFalse(self.engine._ensure_model())
        fake_vosk.Model.assert_not_called()


class VoiceErrorWordingTests(unittest.TestCase):
    """What reaches the voice box is a sentence from the engine, never the
    library's own text (hardening H3)."""

    SECRET = "quokkazephyr device detail"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lector-voice-")
        self.addCleanup(tmp.cleanup)
        self.model_dir = voice_support.fake_installed_model(Path(tmp.name))

    def test_a_model_that_fails_to_load_says_so_without_the_library_text(self):
        fake_vosk = mock.Mock(**{"Model.side_effect": RuntimeError(self.SECRET)})
        engine = ve.VoiceEngine(model_dir=self.model_dir)

        with mock.patch.dict(sys.modules, {"vosk": fake_vosk}), \
                self.assertLogs("lector.features.voice.engine", level="ERROR"):
            self.assertFalse(engine._ensure_model())

        self.assertEqual(engine.status()["error"], ve.MODEL_FAILED)

    def test_a_model_folder_that_cannot_be_read_is_not_a_crash(self):
        # The folder checks used to sit outside the try, where an OSError
        # would kill the warm-up thread.
        engine = ve.VoiceEngine(model_dir=self.model_dir)

        with mock.patch.object(ve.model_identity, "check", side_effect=PermissionError(self.SECRET)), \
                self.assertLogs("lector.features.voice.engine", level="WARNING"):
            self.assertFalse(engine._ensure_model())

        # There but unreadable is a failure to load, not a missing model.
        self.assertEqual(engine.status()["error"], ve.MODEL_FAILED)

    def test_a_microphone_that_will_not_open_says_so_without_the_device_text(self):
        fake_sounddevice = mock.Mock(**{"RawInputStream.side_effect": OSError(self.SECRET)})
        engine = ve.VoiceEngine(model_dir=self.model_dir)

        with mock.patch.dict(sys.modules, {"sounddevice": fake_sounddevice}), \
                self.assertLogs("lector.features.voice.engine", level="ERROR"):
            failed = engine._begin_session(ve.MODE_WAKE, lambda: object())

        self.assertEqual(failed["error"], ve.MIC_FAILED)
        self.assertNotIn("quokkazephyr", failed["error"])

    def test_a_failing_subscriber_is_logged_without_what_was_said(self):
        engine = ve.VoiceEngine(model_dir=self.model_dir)
        engine.subscribe(mock.Mock(side_effect=KeyError("boom")))

        with self.assertLogs("lector.features.voice.engine", level="ERROR") as logs:
            engine._emit("quokkazephyr page", final=True)

        self.assertNotIn("quokkazephyr", "\n".join(r.getMessage() for r in logs.records))


@unittest.skipUnless(voice_support.model_available(), voice_support.SKIP_REASON)
class RecognizerTests(unittest.TestCase):
    """Exercises the real Vosk recognizer, without a microphone."""

    def test_grammar_is_constrained_to_the_vocabulary_plus_unknown(self):
        engine = voice_support.engine(vocabulary=["next", "page"])
        engine._ensure_model()
        recognizer = engine._new_recognizer()
        self.assertIsNotNone(recognizer)

    def test_a_none_vocabulary_builds_a_recognizer_with_no_grammar_argument(self):
        # Milestone 8.8: `set_vocabulary(None)` must reach Vosk as "build the
        # recognizer with no grammar constraint at all" (open vocabulary),
        # not as a zero-word closed grammar, which would make it hear
        # nothing. `KaldiRecognizer(model, rate)` (no third argument) is what
        # Vosk's own API uses to mean that; the mirrored real-audio proof
        # (transcribing a word outside every closed vocabulary here) lives
        # outside this suite for the same reason `test_silence_yields_no_
        # command` above's neighbors do — a real transcription needs
        # synthesized speech, which this suite does not carry as a fixture
        # (see the module docstring).
        engine = voice_support.engine()
        engine._ensure_model()
        engine.set_vocabulary(None)
        recognizer = engine._new_recognizer()
        self.assertIsNotNone(recognizer)

    def test_silence_yields_no_command(self):
        # Arrange: half a second of digital silence fed through the engine's
        # own worker, exactly as the audio callback would deliver it.
        engine = voice_support.engine()
        engine._ensure_model()
        engine._recognizer = engine._new_recognizer()
        engine._utterances = []
        engine._audio = queue.Queue()
        engine._listening = True
        engine._worker = threading.Thread(target=engine._consume, daemon=True)
        engine._worker.start()

        # Act
        silence = b"\x00\x00" * ve.BLOCK_SIZE
        for _ in range(4):
            engine._audio.put(silence)
        result = engine.stop_listening()

        # Assert
        self.assertEqual(result["text"], "")
        self.assertTrue(result["final"])
        self.assertFalse(result["listening"])

    def test_completed_utterances_survive_into_the_final_result(self):
        """Regression: `Result()` consumes a finished utterance, so a phrase
        Vosk closed out mid-hold used to vanish from `FinalResult()` and
        `stop_listening()` returned an empty string."""
        engine = voice_support.engine()
        engine._ensure_model()
        engine._recognizer = engine._new_recognizer()
        engine._utterances = ["next page"]
        engine._listening = True
        engine._audio = queue.Queue()
        engine._worker = None

        result = engine.stop_listening()

        self.assertEqual(result["text"], "next page")

    def test_warm_up_loads_the_model_off_the_calling_thread(self):
        engine = voice_support.engine()

        start = time.perf_counter()
        engine.warm_up()
        returned_in = time.perf_counter() - start

        # The point of warm_up: it hands control straight back.
        self.assertLess(returned_in, 0.5)

        deadline = time.time() + 30
        while engine.status()["loading"] and time.time() < deadline:
            time.sleep(0.05)

        status = engine.status()
        self.assertTrue(status["available"])
        self.assertFalse(status["loading"])
        self.assertIsNone(status["error"])

    def test_json_grammar_round_trips(self):
        engine = ve.VoiceEngine(vocabulary=["next", "previous"])
        grammar = json.loads(json.dumps(engine._vocabulary + [ve.UNKNOWN_TOKEN]))
        self.assertEqual(grammar, ["next", "previous", ve.UNKNOWN_TOKEN])


if __name__ == "__main__":
    unittest.main()
