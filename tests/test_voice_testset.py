"""Tests for the voice accuracy test set's definition (`scripts/voice_testset.py`).

The recordings themselves are the developer's and are not in the repo; what
is tested here is that the prompts they are recorded against are right — a
prompt whose expected text the app would not act on would score the
recognizer against something it could never get right. Run with:

    python -m unittest discover -s tests
"""
import importlib
import io
import sys
import tempfile
import unittest
import wave
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import voice_testset as vt  # noqa: E402

from lector.features.voice import command_grammar, reference, router  # noqa: E402


class NumberWordsTest(unittest.TestCase):
    def test_reads_back_through_the_grammar_as_the_same_page(self):
        for n in (1, 7, 12, 19, 20, 47, 100, 105, 999):
            with self.subTest(n=n):
                parsed = command_grammar.parse(f"go to page {vt.number_words(n)}")
                self.assertEqual(parsed["page"], n)

    def test_round_tens_have_no_trailing_word(self):
        self.assertEqual(vt.number_words(40), "forty")

    def test_rejects_numbers_the_grammar_cannot_say(self):
        with self.assertRaises(ValueError):
            vt.number_words(1000)


class WordErrorRateTest(unittest.TestCase):
    def test_identical_text_has_no_edits(self):
        self.assertEqual(vt.word_error_rate("next page", "Next page."), (0, 2))

    def test_counts_substitutions_insertions_and_deletions(self):
        self.assertEqual(vt.word_error_rate("go to page five", "go page nine"), (2, 4))
        self.assertEqual(vt.word_error_rate("next", "next page"), (1, 1))

    def test_nothing_heard_is_every_word_missed(self):
        self.assertEqual(vt.word_error_rate("save the file", ""), (3, 3))


class PromptsTest(unittest.TestCase):
    def setUp(self):
        self.prompts = vt.build_prompts()

    def test_every_expected_text_resolves_to_a_command_on_its_screen(self):
        for prompt in self.prompts:
            with self.subTest(text=prompt.text, context=prompt.context):
                self.assertIsNotNone(router.resolve(prompt.context, prompt.text)["command"])

    def test_every_registry_phrase_is_covered(self):
        spoken = {p.text for p in self.prompts}
        for command in reference.commands():
            for phrase in command["phrases"]:
                if "{" in phrase:
                    continue
                with self.subTest(phrase=phrase):
                    self.assertIn(phrase.lower(), spoken)

    def test_each_phrase_is_said_repeats_times(self):
        # A pattern says a different value each repeat ("page three", "page
        # seven"), so this counts takes per phrase rather than per text.
        phrases = len(vt._registry_phrases()) + len(vt.HIGHLIGHT_SPECS)
        self.assertEqual(len(self.prompts), phrases * vt.REPEATS)
        self.assertEqual({p.repeat for p in self.prompts}, set(range(vt.REPEATS)))

    def test_ids_are_unique(self):
        ids = [p.id for p in self.prompts]
        self.assertEqual(len(ids), len(set(ids)))

    def test_page_prompts_stay_inside_the_sample_document(self):
        pages = [command_grammar.parse(p.text)["page"] for p in self.prompts if p.kind == vt.KIND_PAGE]
        self.assertTrue(pages)
        self.assertLessEqual(max(pages), vt.SAMPLE_PAGE_COUNT)

    def test_highlight_words_are_on_the_sample_page(self):
        page = vt.normalize(" ".join(vt.SAMPLE_TEXT))
        for _, words, _ in vt.HIGHLIGHT_SPECS:
            with self.subTest(words=words):
                self.assertIn(vt.normalize(words), page)


class CommandSignatureTest(unittest.TestCase):
    def test_ignores_how_a_command_was_matched(self):
        a = {"intent": "NEXT_PAGE", "phrase": "next page", "matched": "next page", "score": 1.0}
        b = {"intent": "NEXT_PAGE", "phrase": "next pag", "matched": "next page", "score": 0.9}
        self.assertEqual(vt.command_signature(a), vt.command_signature(b))

    def test_keeps_what_a_command_does(self):
        self.assertNotEqual(
            vt.command_signature({"intent": "GOTO_PAGE", "page": 5}),
            vt.command_signature({"intent": "GOTO_PAGE", "page": 9}),
        )


class FolderStateTest(unittest.TestCase):
    """The recorder counts only its own takes as recorded."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lector-testset-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.prompts = vt.build_prompts()[:3]

    def _wav(self, prompt):
        (self.dir / prompt.file).write_bytes(b"RIFF")

    def test_the_default_folder_is_the_developers_own_under_the_test_set(self):
        self.assertEqual(vt.TESTSET_DIR, vt.TESTSET_ROOT / "ipsit")

    def test_a_take_the_recorder_saved_counts_as_recorded(self):
        self._wav(self.prompts[0])
        manifest = {"items": [vt.manifest_entry(self.prompts[0])]}
        state = vt.folder_state(self.prompts, manifest, self.dir)
        self.assertEqual(state.recorded, (self.prompts[0].id,))
        self.assertEqual(state.remaining, (self.prompts[1].id, self.prompts[2].id))
        self.assertEqual(state.foreign, ())

    def test_a_wav_without_the_recorders_mark_is_foreign_not_recorded(self):
        for prompt in self.prompts[:2]:
            self._wav(prompt)
        unmarked = {k: v for k, v in vt.manifest_entry(self.prompts[0]).items() if k != vt.SOURCE_KEY}
        state = vt.folder_state(self.prompts, {"items": [unmarked]}, self.dir)
        self.assertEqual(state.recorded, ())
        self.assertEqual(state.foreign, (self.prompts[0].id, self.prompts[1].id))

    def test_a_manifest_entry_without_its_wav_still_remains_to_record(self):
        manifest = {"items": [vt.manifest_entry(self.prompts[0])]}
        state = vt.folder_state(self.prompts, manifest, self.dir)
        self.assertIn(self.prompts[0].id, state.remaining)


def _load_script(name: str):
    return importlib.import_module(name)  # `SCRIPTS` is on sys.path


class RecorderStartTest(unittest.TestCase):
    """What the recorder says and does before it opens the microphone."""

    def setUp(self):
        self.recorder = _load_script("record_voice_testset")
        tmp = tempfile.TemporaryDirectory(prefix="lector-testset-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.prompts = vt.build_prompts()

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["record_voice_testset.py", "--dir", str(self.dir), *argv]), \
                mock.patch.object(self.recorder, "Recorder", side_effect=AssertionError("microphone opened")), \
                redirect_stdout(out), redirect_stderr(err):
            code = self.recorder.main()
        return code, out.getvalue(), err.getvalue()

    def test_it_refuses_a_folder_holding_clips_it_did_not_record(self):
        for prompt in self.prompts[:4]:
            (self.dir / prompt.file).write_bytes(b"RIFF")
        code, _, err = self._main()
        self.assertEqual(code, 1)
        self.assertIn("4 clip(s)", err)
        self.assertIn("did not make", err)
        self.assertIn(self.prompts[0].file, err)
        self.assertFalse((self.dir / vt.MANIFEST_NAME).exists())

    def test_it_says_how_many_are_recorded_and_how_many_remain(self):
        for prompt in self.prompts:
            (self.dir / prompt.file).write_bytes(b"RIFF")
        vt.save_manifest({"items": [vt.manifest_entry(p) for p in self.prompts]}, self.dir)
        code, out, _ = self._main()
        self.assertEqual(code, 0)
        self.assertIn(f"{len(self.prompts)} of {len(self.prompts)} prompts already recorded here; 0 remain.", out)

    def test_an_unknown_redo_id_is_an_error_not_a_silent_no_op(self):
        code, _, err = self._main("--redo", "no-such-prompt")
        self.assertEqual(code, 1)
        self.assertIn("no-such-prompt", err)


class SampleTest(unittest.TestCase):
    """`--sample N`: the same N different phrases every time."""

    def setUp(self):
        self.prompts = vt.build_prompts()

    def test_the_same_n_picks_the_same_phrases_every_time(self):
        first = [p.id for p in vt.sample_prompts(self.prompts, 30)]
        again = [p.id for p in vt.sample_prompts(vt.build_prompts(), 30)]
        self.assertEqual(first, again)

    def test_n_different_phrases_one_take_each(self):
        sample = vt.sample_prompts(self.prompts, 30)
        self.assertEqual(len(sample), 30)
        self.assertEqual(len({p.text for p in sample}), 30)
        self.assertTrue(all(p.repeat == 0 for p in sample))

    def test_an_impossible_size_is_an_error(self):
        for n in (0, len(self.prompts)):
            with self.subTest(n=n), self.assertRaises(ValueError):
                vt.sample_prompts(self.prompts, n)


class TakeCheckTest(unittest.TestCase):
    """The recorder records a take again when its speech touches either end
    or nothing was heard, judged by the app's own voice-activity detector."""

    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "hey_lector.wav"

    def setUp(self):
        from lector.features.voice import audio_frontend

        self.recorder = _load_script("record_voice_testset")
        self.vad = audio_frontend.SileroVAD()
        if not self.vad.is_available():
            self.skipTest("no VAD model")
        with wave.open(str(self.FIXTURE)) as w:
            self.speech = w.readframes(w.getnframes())
        self.pad = b"\x00\x00" * (vt.SAMPLE_RATE // 2)

    def test_speech_with_room_either_side_is_kept(self):
        check = self.recorder.check_take(self.pad + self.speech + self.pad, self.vad)
        self.assertIsNone(check.problem)
        self.assertGreater(check.lead_ms, 100)
        self.assertGreater(check.trail_ms, 100)

    def test_speech_cut_off_at_the_end_is_recorded_again(self):
        cut = (self.pad + self.speech)[: len(self.pad) + int(len(self.speech) * 0.45) // 2 * 2]
        check = self.recorder.check_take(cut, self.vad)
        self.assertIn("end", check.problem)

    def test_speech_from_the_first_sample_is_recorded_again(self):
        start = int(0.2 * vt.SAMPLE_RATE) * 2  # into the first word
        check = self.recorder.check_take(self.speech[start:] + self.pad, self.vad)
        self.assertIn("beginning", check.problem)

    def test_silence_is_recorded_again(self):
        check = self.recorder.check_take(self.pad * 4, self.vad)
        self.assertIsNone(check.lead_ms)
        self.assertIn("Nothing was heard", check.problem)


class RecorderSelectionTest(unittest.TestCase):
    def setUp(self):
        self.recorder = _load_script("record_voice_testset")
        tmp = tempfile.TemporaryDirectory(prefix="lector-testset-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.prompts = vt.build_prompts()

    def test_like_records_the_prompts_another_folder_holds(self):
        held = self.prompts[:5]
        vt.save_manifest({"items": [vt.manifest_entry(p) for p in held]}, self.dir)
        chosen = self.recorder.select_prompts(self.prompts, None, self.dir)
        self.assertEqual([p.id for p in chosen], [p.id for p in held])

    def test_the_manifest_records_the_input_device(self):
        device = {"name": "Microphone (Example)", "host_api": "MME", "sample_rate": vt.SAMPLE_RATE}
        manifest = {"items": []}
        self.recorder._save_entry(manifest, self.prompts[0], self.dir, device)
        item = vt.load_manifest(self.dir)["items"][0]
        self.assertEqual(item["device"], device)
        self.assertEqual(item[vt.SOURCE_KEY], vt.RECORDER_SOURCE)

    def test_a_kept_take_is_written_with_its_manifest_entry(self):
        device = {"name": "Mic", "host_api": "MME", "sample_rate": vt.SAMPLE_RATE}
        manifest = {"items": []}
        prompt = self.prompts[0]
        self.recorder._keep_take(manifest, prompt, self.dir, device, b"\x00\x00" * 160)
        self.assertTrue((self.dir / prompt.file).exists())
        self.assertEqual([i["id"] for i in vt.load_manifest(self.dir)["items"]], [prompt.id])

    def test_a_take_that_fails_to_write_leaves_no_clip_behind(self):
        # A half-written WAV under its final name, with no manifest entry,
        # read as a clip the recorder did not make and blocked the next run.
        prompt = self.prompts[0]
        with mock.patch("wave.Wave_write.writeframes", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            self.recorder.write_wav(self.dir / prompt.file, b"\x00\x00" * 160)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_microphone_is_closed_when_the_device_cannot_be_named(self):
        recorder = mock.Mock()
        with mock.patch.object(self.recorder, "Recorder", return_value=recorder), \
                mock.patch.object(self.recorder, "input_device", side_effect=OSError("no device")), \
                redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            self.recorder._record_session(self.prompts[:1], {"items": []}, self.dir, mock.Mock())
        recorder.close.assert_called_once_with()


class EvalHelpersTest(unittest.TestCase):
    def setUp(self):
        self.eval = _load_script("eval_voice")

    def test_percentile_is_the_nearest_rank(self):
        values = [0.1 * i for i in range(1, 11)]
        self.assertAlmostEqual(self.eval.percentile(values, 0.5), 0.5)
        self.assertAlmostEqual(self.eval.percentile(values, 0.9), 0.9)
        self.assertEqual(self.eval.percentile([], 0.5), 0.0)

    def test_results_are_not_appended_under_another_versions_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / vt.RESULTS_NAME).write_text("time\tlabel\tmodel\n", encoding="utf-8")
            row = {"time": "t", "label": "x", "model": "m", "latency_ms": 1.0}
            self.assertFalse(self.eval.append_result(directory, row))
            self.assertEqual((directory / vt.RESULTS_NAME).read_text(encoding="utf-8"), "time\tlabel\tmodel\n")

    def test_results_start_a_file_with_their_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            row = {"label": "x", "latency_ms": 12.5}
            self.assertTrue(self.eval.append_result(directory, row))
            self.assertTrue(self.eval.append_result(directory, row))
            lines = (directory / vt.RESULTS_NAME).read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["label\tlatency_ms", "x\t12.5000", "x\t12.5000"])

    def test_a_label_cannot_break_the_results_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertTrue(self.eval.append_result(directory, {"label": "a\tb\nc", "n": 1}))
            lines = (directory / vt.RESULTS_NAME).read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["label\tn", "a b c\t1"])

    def test_draining_a_stuck_engine_gives_up(self):
        engine = mock.Mock()
        engine._audio.empty.return_value = False  # a worker that died
        with mock.patch.object(self.eval, "DRAIN_TIMEOUT_SECONDS", 0.05):
            with self.assertRaises(TimeoutError):
                self.eval._drain(engine)

    def test_peak_ram_on_a_mac_is_read_as_bytes(self):
        resource = mock.Mock(RUSAGE_SELF=0)
        resource.getrusage.return_value.ru_maxrss = 200 * 1024 * 1024  # bytes on macOS
        with mock.patch.object(self.eval.sys, "platform", "darwin"), \
                mock.patch.dict("sys.modules", {"resource": resource}):
            self.assertAlmostEqual(self.eval.peak_working_set_mb(), 200.0)

    def test_peak_ram_on_linux_is_read_as_kilobytes(self):
        resource = mock.Mock(RUSAGE_SELF=0)
        resource.getrusage.return_value.ru_maxrss = 200 * 1024  # KB on Linux
        with mock.patch.object(self.eval.sys, "platform", "linux"), \
                mock.patch.dict("sys.modules", {"resource": resource}):
            self.assertAlmostEqual(self.eval.peak_working_set_mb(), 200.0)

    def test_end_of_speech_is_after_the_last_window_the_vad_calls_speech(self):
        class Vad:
            def reset(self):
                pass

            def speech_probabilities(self, samples):
                return [0.1, 0.9, 0.8, 0.2, 0.1]

        pcm = b"\0\0" * (5 * 512)
        self.assertEqual(self.eval.end_of_speech(pcm, Vad()), 3 * 512)

    def test_no_speech_has_no_end_of_speech(self):
        class Vad:
            def reset(self):
                pass

            def speech_probabilities(self, samples):
                return [0.1, 0.2]

        self.assertIsNone(self.eval.end_of_speech(b"\0\0" * 1024, Vad()))


if __name__ == "__main__":
    unittest.main()
