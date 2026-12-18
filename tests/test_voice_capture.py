"""The microphone's standby, pre-roll and release tail (`voice/capture.py`),
and how `VoiceEngine` uses them.

Measured before this existed (CHANGELOG, "speech start and end cut off"): the
stream opened on key press, so the first sample came 70-80 ms after it, and
`stream.stop()` on release dropped the partly filled block, so the last sample
kept was 34-124 ms before the key-up. These pin the fixes without a
microphone: a stand-in `sounddevice` whose stream the test drives block by
block, and a stand-in recognizer that records what it was fed.

Run with:

    python -m unittest discover -s tests
"""
import json
import queue
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

import voice_support

from lector.features.voice import capture, wake  # noqa: E402
from lector.features.voice import engine as ve  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _block(n: int) -> bytes:
    """A 50 ms block whose samples all hold `n`, so the order is readable."""
    return n.to_bytes(2, "little", signed=True) * ve.BLOCK_SIZE


def _labels(blocks) -> list[int]:
    return [int.from_bytes(b[:2], "little", signed=True) for b in blocks]


class FakeStream:
    """Stands in for `sounddevice.RawInputStream`. `deliver()` plays one block
    through the callback, as PortAudio's thread would."""

    instances: list = []

    def __init__(self, samplerate, blocksize, dtype, channels, callback):
        self.callback = callback
        self.active = False
        self.closed = False
        FakeStream.instances.append(self)

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        self.closed = True

    def deliver(self, block: bytes) -> None:
        self.callback(block, len(block) // 2, None, None)


def _fake_sounddevice():
    FakeStream.instances = []
    return mock.patch.dict(sys.modules, {"sounddevice": types.SimpleNamespace(RawInputStream=FakeStream)})


class FakeRecognizer:
    def __init__(self, final: str = ""):
        self.fed: list[bytes] = []
        self.final = final

    def AcceptWaveform(self, data):  # noqa: N802 - Vosk's name
        self.fed.append(bytes(data))
        return False

    def PartialResult(self):  # noqa: N802
        return '{"partial": ""}'

    def FinalResult(self):  # noqa: N802
        return json.dumps({"text": self.final})


class MicrophoneTests(unittest.TestCase):
    def setUp(self):
        patcher = _fake_sounddevice()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mic = capture.Microphone(ve.SAMPLE_RATE, ve.BLOCK_SIZE)
        self.mic.open()
        self.stream = FakeStream.instances[-1]

    def test_a_session_starts_with_the_half_second_before_it(self):
        for n in range(15):  # 750 ms before the press
            self.stream.deliver(_block(n))
        sink = queue.Queue()

        self.mic.attach(sink, pre_roll=True)
        self.stream.deliver(_block(99))

        # 500 ms of pre-roll (ten 50 ms blocks), then the live audio, in order.
        self.assertEqual(_labels(sink.queue), [*range(5, 15), 99])

    def test_without_pre_roll_only_live_audio_is_sent(self):
        self.stream.deliver(_block(1))
        sink = queue.Queue()
        self.mic.attach(sink, pre_roll=False)
        self.stream.deliver(_block(2))
        self.assertEqual(_labels(sink.queue), [2])

    def test_nothing_reaches_a_detached_session(self):
        sink = queue.Queue()
        self.mic.attach(sink, pre_roll=False)
        self.mic.detach()
        self.stream.deliver(_block(1))
        self.assertTrue(sink.empty())

    def test_closing_forgets_the_audio_it_held(self):
        self.stream.deliver(_block(1))
        self.mic.close()
        self.mic.open()
        sink = queue.Queue()

        self.mic.attach(sink, pre_roll=True)

        self.assertTrue(sink.empty())
        self.assertTrue(self.stream.closed)

    def test_the_tail_waits_for_that_much_more_audio(self):
        def feed():
            for n in range(20):
                time.sleep(0.005)
                self.stream.deliver(_block(n))

        feeder = threading.Thread(target=feed)
        feeder.start()
        started = time.monotonic()

        self.mic.wait_for_tail(0.25)  # five 50 ms blocks

        self.assertLess(time.monotonic() - started, 0.5)
        self.assertGreaterEqual(self.mic._delivered, 5 * ve.BLOCK_SIZE)
        feeder.join()

    def test_a_stream_that_is_not_running_has_no_tail_to_wait_for(self):
        self.stream.active = False
        started = time.monotonic()
        self.mic.wait_for_tail(0.25)
        self.assertLess(time.monotonic() - started, 0.05)

    def test_a_stream_that_stops_delivering_does_not_hold_the_release(self):
        started = time.monotonic()
        self.mic.wait_for_tail(0.05)
        waited = time.monotonic() - started
        self.assertLess(waited, 0.05 + capture.TAIL_TIMEOUT_SLACK_SECONDS + 0.1)

    def test_a_new_session_does_not_hear_the_last_commands_audio_again(self):
        first = queue.Queue()
        self.mic.attach(first, pre_roll=True)
        for n in range(3):
            self.stream.deliver(_block(n))
        self.mic.mark_spent()
        self.mic.detach()
        self.stream.deliver(_block(7))
        second = queue.Queue()

        self.mic.attach(second, pre_roll=True)

        # Re-pressed within half a second: the pre-roll starts where the last
        # command ended, not with the end of it ("page next page").
        self.assertEqual(_labels(second.queue), [7])

    def test_audio_only_the_wake_listener_heard_still_counts_as_pre_roll(self):
        wake = queue.Queue()
        self.mic.attach(wake, pre_roll=False)
        for n in range(3):
            self.stream.deliver(_block(n))
        self.mic.detach()  # a key taking over from wake listening
        hold = queue.Queue()

        self.mic.attach(hold, pre_roll=True)

        self.assertEqual(_labels(hold.queue), [0, 1, 2])

    def test_a_stream_that_stopped_running_is_reopened(self):
        sink = queue.Queue()
        self.mic.attach(sink, pre_roll=False)
        self.stream.active = False  # the device went away

        self.mic.open()

        fresh = FakeStream.instances[-1]
        self.assertIsNot(fresh, self.stream)
        self.assertTrue(self.stream.closed)
        fresh.deliver(_block(5))
        self.assertEqual(_labels(sink.queue), [5])  # the session kept its sink

    def test_a_stream_that_stopped_delivering_is_reopened(self):
        # Running by its own account, but silent: a removed device under MME.
        self.mic._last_delivery -= capture.STALE_STREAM_SECONDS + 1
        self.mic.open()
        self.assertIsNot(FakeStream.instances[-1], self.stream)

    def test_a_healthy_stream_is_kept(self):
        self.stream.deliver(_block(1))
        self.mic.open()
        self.assertIs(FakeStream.instances[-1], self.stream)

    def test_the_tail_ends_early_when_cut(self):
        cut = threading.Event()
        threading.Timer(0.02, cut.set).start()
        started = time.monotonic()
        self.mic.wait_for_tail(0.25, cut=cut)
        self.assertLess(time.monotonic() - started, 0.2)

    def test_a_stream_that_will_not_start_leaves_the_microphone_closed(self):
        mic = capture.Microphone(ve.SAMPLE_RATE, ve.BLOCK_SIZE)
        with mock.patch.object(FakeStream, "start", side_effect=OSError("no device")):
            with self.assertRaises(OSError):
                mic.open()
        self.assertFalse(mic.is_open)


class AudioHistoryTests(unittest.TestCase):
    def test_audio_from_a_time_onwards(self):
        history = capture.AudioHistory(ve.SAMPLE_RATE, seconds=8)
        for n in range(4):
            history.add(_block(n))  # 0-50, 50-100, 100-150, 150-200 ms

        after = history.since(0.125)  # half-way through block 2

        self.assertEqual(len(after), (ve.BLOCK_SIZE // 2 + ve.BLOCK_SIZE) * 2)
        self.assertEqual(_labels([after[:2], after[-2:]]), [2, 3])

    def test_only_the_last_seconds_are_kept(self):
        history = capture.AudioHistory(ve.SAMPLE_RATE, seconds=0.1)
        for n in range(4):
            history.add(_block(n))
        self.assertEqual(_labels([history.since(0.0)[:2]]), [2])

    def test_an_unknown_time_replays_nothing(self):
        history = capture.AudioHistory(ve.SAMPLE_RATE, seconds=8)
        history.add(_block(1))
        self.assertEqual(history.since(None), b"")

    def test_clearing_starts_the_count_again(self):
        history = capture.AudioHistory(ve.SAMPLE_RATE, seconds=8)
        history.add(_block(1))
        history.clear()
        history.add(_block(2))
        self.assertEqual(_labels([history.since(0.0)[:2]]), [2])


class StandbyTests(unittest.TestCase):
    """`VoiceEngine.set_standby` and push-to-talk on top of it."""

    def setUp(self):
        patcher = _fake_sounddevice()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model_dir = Path(tempfile.mkdtemp(prefix="lector-fake-model-"))
        self.addCleanup(shutil.rmtree, self.model_dir, ignore_errors=True)
        voice_support.fake_installed_model(self.model_dir)
        self.engine = ve.VoiceEngine(model_dir=self.model_dir)
        self.recognizer = FakeRecognizer()
        # A loaded model is not needed to route audio: the recognizer is ours.
        self.engine._ensure_model = lambda: True
        self.engine._new_recognizer = lambda *args, **kwargs: self.recognizer
        self.finals = []
        self.engine.subscribe(lambda p: self.finals.append(p) if p["final"] else None)
        self.addCleanup(self.engine.shutdown)

    def _stream(self) -> FakeStream:
        return FakeStream.instances[-1]

    def _drain(self):
        deadline = time.monotonic() + 2
        while not self.engine._audio.empty() and time.monotonic() < deadline:
            time.sleep(0.005)

    def test_standby_opens_the_microphone_and_clearing_it_closes_it(self):
        self.assertTrue(self.engine.set_standby(True)["microphone_open"])
        self.assertFalse(self.engine.set_standby(False)["microphone_open"])
        self.assertTrue(self._stream().closed)

    def test_no_standby_without_a_speech_model(self):
        engine = ve.VoiceEngine(model_dir=self.model_dir / "missing")
        self.assertFalse(engine.set_standby(True)["microphone_open"])

    def test_standby_alone_decodes_nothing(self):
        self.engine.set_standby(True)
        for n in range(5):
            self._stream().deliver(_block(n))
        self.assertEqual(self.recognizer.fed, [])

    def test_a_hold_from_standby_starts_with_the_half_second_before_the_press(self):
        self.engine.set_standby(True)
        for n in range(12):
            self._stream().deliver(_block(n))

        self.engine.start_listening()
        self._stream().deliver(_block(50))
        self._drain()

        self.assertEqual(_labels(self.recognizer.fed), [*range(2, 12), 50])

    def test_release_keeps_capturing_for_the_tail(self):
        self.engine.set_standby(True)
        self.engine.start_listening()
        stream = self._stream()

        def keep_talking():
            for n in range(100, 110):
                time.sleep(0.01)
                stream.deliver(_block(n))

        talker = threading.Thread(target=keep_talking)
        talker.start()
        self.engine.stop_listening()
        talker.join()

        # 250 ms after the release call: five 50 ms blocks reached the
        # recognizer before the session closed.
        self.assertGreaterEqual(len([n for n in _labels(self.recognizer.fed) if n >= 100]), 5)
        self.assertEqual(len(self.finals), 1)

    def test_after_a_hold_standby_keeps_the_microphone_open(self):
        self.engine.set_standby(True)
        self.engine.start_listening()
        self.engine._release_tail_seconds = 0
        self.engine.stop_listening()
        self.assertTrue(self.engine.status()["microphone_open"])
        self.assertEqual(len(FakeStream.instances), 1)  # never reopened

    def test_without_standby_a_hold_closes_the_microphone_when_done(self):
        self.engine.start_listening()
        self.engine._release_tail_seconds = 0
        self.engine.stop_listening()
        self.assertFalse(self.engine.status()["microphone_open"])

    def test_losing_focus_mid_hold_waits_for_the_hold_to_end(self):
        self.engine.set_standby(True)
        self.engine.start_listening()
        self.engine.set_standby(False)
        self.assertTrue(self.engine.status()["microphone_open"])
        self.engine._release_tail_seconds = 0
        self.engine.stop_listening()
        self.assertFalse(self.engine.status()["microphone_open"])

    def test_a_second_release_during_the_tail_is_ignored(self):
        self.engine.start_listening()
        stream = self._stream()
        second = {}

        def release_again():
            time.sleep(0.05)
            second.update(self.engine.stop_listening())
            for n in range(10):
                stream.deliver(_block(n))

        other = threading.Thread(target=release_again)
        other.start()
        self.engine.stop_listening()
        other.join()

        self.assertEqual(second["text"], "")
        self.assertEqual(len(self.finals), 1)

    def test_shutdown_closes_the_microphone(self):
        self.engine.set_standby(True)
        self.engine.shutdown()
        self.assertFalse(self.engine.status()["microphone_open"])

    def _one_recognizer_per_session(self, finals: list[str]) -> list:
        """Each new recognizer says the next of `finals` when asked."""
        made = []

        def make(*args, **kwargs):
            recognizer = FakeRecognizer(final=finals[len(made)])
            made.append(recognizer)
            return recognizer

        self.engine._new_recognizer = make
        return made

    def test_a_press_during_the_release_tail_starts_a_new_hold(self):
        made = self._one_recognizer_per_session(["next page", "previous page"])
        self.engine.set_standby(True)
        self.engine.start_listening()
        releasing = threading.Thread(target=self.engine.stop_listening)
        releasing.start()
        time.sleep(0.05)  # inside the 250 ms tail; the stream is silent

        started = time.monotonic()
        status = self.engine.start_listening()
        took = time.monotonic() - started
        releasing.join()

        # The press cut the tail short and was not swallowed by it.
        self.assertLess(took, 0.2)
        self.assertTrue(status["listening"])
        self.assertTrue(self.engine.status()["listening"])
        self._stream().deliver(_block(77))
        self._drain()
        self.assertEqual(len(made), 2)
        self.assertEqual(_labels(made[1].fed), [77])
        # The first hold still produced its own result, not the second's.
        self.assertEqual([f["text"] for f in self.finals], ["next page"])
        self.engine._release_tail_seconds = 0
        self.assertEqual(self.engine.stop_listening()["text"], "previous page")

    def test_a_hold_does_not_start_with_the_previous_ones_audio(self):
        made = self._one_recognizer_per_session(["", ""])
        self.engine._release_tail_seconds = 0
        self.engine.set_standby(True)
        self.engine.start_listening()
        for n in range(3):
            self._stream().deliver(_block(n))
        self._drain()
        self.engine.stop_listening()
        self._stream().deliver(_block(4))

        self.engine.start_listening()
        self._stream().deliver(_block(5))
        self._drain()

        self.assertEqual(_labels(made[1].fed), [4, 5])

    def test_a_press_reopens_a_standby_stream_that_died(self):
        self.engine.set_standby(True)
        dead = self._stream()
        dead.active = False  # the headset was switched off

        self.engine.start_listening()
        fresh = self._stream()
        fresh.deliver(_block(9))
        self._drain()

        self.assertIsNot(fresh, dead)
        self.assertEqual(_labels(self.recognizer.fed), [9])


class VoiceFocusBridgeTests(unittest.TestCase):
    """`Api.set_voice_focus`: standby is wanted exactly while a Lector window
    is in front *and* push-to-talk is on (docs/PRD.md § Privacy)."""

    def setUp(self):
        from lector import api as api_module
        from lector.features.settings import store

        folder = tempfile.mkdtemp(prefix="lector-settings-")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        patcher = mock.patch.object(store, "_settings_path", lambda: Path(folder) / "settings.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = api_module.Api()
        self.addCleanup(self.api.shutdown_ocr)
        self.addCleanup(self.api.shutdown_voice)
        self.standby = []
        self.api._voice.set_standby = lambda wanted: self.standby.append(wanted) or {}

    def test_in_front_with_push_to_talk_on_wants_standby(self):
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(True)
        self.assertIs(self.standby[-1], True)

    def test_blur_or_minimise_ends_it(self):
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(True)
        self.api.set_voice_focus(False)
        self.assertIs(self.standby[-1], False)

    def test_turning_push_to_talk_off_ends_it(self):
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(True)
        self.api.set_voice_activation(False, False)
        self.assertIs(self.standby[-1], False)

    def test_turning_push_to_talk_back_on_while_in_front_resumes_it(self):
        self.api.set_voice_activation(False, False)
        self.api.set_voice_focus(True)
        self.assertIs(self.standby[-1], False)
        self.api.set_voice_activation(True, False)
        self.assertIs(self.standby[-1], True)

    def test_never_on_a_guess_before_the_page_reports_focus(self):
        self.api.set_voice_activation(True, False)
        self.assertIs(self.standby[-1], False)

    def test_a_report_that_arrives_late_is_ignored(self):
        # Focus then a quick Alt-Tab: two bridge calls on two threads, and
        # the older "in front" arrives last. It must not reopen standby.
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(False, 200.0)
        self.api.set_voice_focus(True, 100.0)
        self.assertIs(self.standby[-1], False)

    def test_a_newer_page_load_is_heard(self):
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(False, 200.0)
        self.api.set_voice_focus(True, 900.0)
        self.assertIs(self.standby[-1], True)

    def test_a_minimise_from_the_window_always_ends_it(self):
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(True, 100.0)
        self.api.set_voice_focus(False)  # `window.events.minimized`, no stamp
        self.assertIs(self.standby[-1], False)

    def test_a_late_in_front_after_a_minimise_is_ignored(self):
        self.api.set_voice_activation(True, False)
        self.api.set_voice_focus(True, 100.0)
        self.api.set_voice_focus(False)
        self.api.set_voice_focus(True, 100.0)  # the same report, delivered twice
        self.assertIs(self.standby[-1], False)


class WarmUpTests(unittest.TestCase):
    def test_warm_up_starts_the_audio_library_before_any_key_press(self):
        imported = []
        model_dir = Path(tempfile.mkdtemp(prefix="lector-no-model-"))
        self.addCleanup(shutil.rmtree, model_dir, ignore_errors=True)
        engine = ve.VoiceEngine(model_dir=model_dir)
        fake = types.ModuleType("sounddevice")
        real_import = __import__

        def spy(name, *args, **kwargs):
            if name == "sounddevice":
                imported.append(threading.current_thread().name)
                return fake
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=spy):
            engine.warm_up()
            deadline = time.monotonic() + 2
            while engine._warming and time.monotonic() < deadline:
                time.sleep(0.01)

        self.assertEqual(imported, ["voice-model-warmup"])


def _read_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as handle:
        return handle.readframes(handle.getnframes())


@unittest.skipUnless(
    voice_support.model_available() and (FIXTURES / "next_page.wav").exists(),
    "needs a loadable speech model and tests/fixtures/next_page.wav",
)
class WakeReplayTests(unittest.TestCase):
    """A command said straight after "Hey Lector" is heard whole.

    Vosk closes the wake utterance only after a stretch of silence, and the
    command window used to open then, so a command said straight after the
    phrase lost its start (measured with synthesized speech over a room-noise
    floor: nothing heard with pauses of 500 ms or less, "page" at 800 ms).
    The fixtures are synthesized, as tests/test_wake.py's are.
    """

    def setUp(self):
        self.engine = voice_support.engine()
        self.engine._ensure_model()
        self.engine.set_vocabulary(["next page", "previous page"])
        self.finals = []
        self.engine.subscribe(lambda p: self.finals.append(p) if p["final"] else None)

    def _say(self, pause_seconds: float) -> str:
        silence = b"\x00\x00" * int(ve.SAMPLE_RATE * pause_seconds)
        audio = (_read_wav(FIXTURES / "hey_lector.wav") + silence + _read_wav(FIXTURES / "next_page.wav")
                 + b"\x00\x00" * (ve.SAMPLE_RATE * 2))
        self.engine._recognizer = self.engine._new_recognizer(wake.WAKE_GRAMMAR)
        self.engine._mode = ve.MODE_WAKE
        self.engine._wake_history.clear()
        self.engine._command_deadline = time.monotonic() + 60
        step = ve.BLOCK_SIZE * 2
        # The worker's loop, without the thread: each block as the callback
        # would deliver it.
        for start in range(0, len(audio), step):
            chunk = audio[start:start + step]
            if self.engine._mode == ve.MODE_WAKE:
                self.engine._consume_wake_chunk(self.engine._recognizer, chunk)
            else:
                self.engine._consume_command_chunk(self.engine._recognizer, chunk)
            if self.finals:
                break
        return self.finals[-1]["text"] if self.finals else ""

    def test_a_command_said_straight_after_the_phrase_is_heard_whole(self):
        # Without the replay this fixture is heard as "page": the window
        # opened after "next" had already gone to the wake listener.
        self.assertEqual(self._say(0.0), "next page")

    def test_a_command_after_a_long_pause_is_still_heard(self):
        self.assertEqual(self._say(1.2), "next page")


if __name__ == "__main__":
    unittest.main()
