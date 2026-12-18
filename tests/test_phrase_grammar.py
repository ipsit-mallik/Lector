"""Tests for the phrase grammar (voice accuracy work, fix 3).

The recognizer used to be pinned to a flat list of words, plus every word on
the visible page, so Vosk could return any sequence of several hundred words.
It is now pinned to whole phrases (`router.grammar_for`), and the page's words
are only listened for in a second pass over the same audio, once the first
heard a markup trigger (`VoiceEngine._markup_pass`). Run with:

    python -m unittest discover -s tests
"""
import json
import unittest
from unittest import mock

import voice_support  # noqa: F401 - puts src on the path

from lector.bridge.vocabulary import VoiceScope  # noqa: E402
from lector.features.voice import command_grammar as cg  # noqa: E402
from lector.features.voice import engine as ve  # noqa: E402
from lector.features.voice import router  # noqa: E402


class SpokenNumbersTest(unittest.TestCase):
    def test_every_form_reads_back_as_the_same_number(self):
        for n in (1, 13, 20, 47, 100, 105, 340, 999):
            for spoken in cg.spoken_numbers(n):
                with self.subTest(spoken=spoken):
                    self.assertEqual(cg._words_to_number(spoken.split()), n)

    def test_hundreds_with_a_remainder_have_both_forms(self):
        self.assertEqual(cg.spoken_numbers(105), ["one hundred and five", "one hundred five"])

    def test_numbers_the_parser_cannot_read_are_refused(self):
        with self.assertRaises(ValueError):
            cg.spoken_numbers(1000)


class ReadingGrammarTest(unittest.TestCase):
    def test_every_fixed_phrasing_is_a_whole_phrase(self):
        phrases = set(cg.grammar_phrases())
        for phrasings in cg.PHRASES.values():
            for phrasing in phrasings:
                with self.subTest(phrasing=phrasing):
                    self.assertIn(phrasing, phrases)

    def test_go_to_page_runs_to_the_documents_last_page_and_no_further(self):
        phrases = set(cg.grammar_phrases(page_count=12))
        for prefix in cg.GOTO_PREFIXES:
            self.assertIn(f"{prefix} twelve", phrases)
            self.assertNotIn(f"{prefix} thirteen", phrases)

    def test_no_document_means_no_page_numbers(self):
        self.assertNotIn("go to page one", cg.grammar_phrases(page_count=0))

    def test_page_numbers_stop_where_speech_does(self):
        phrases = cg.grammar_phrases(page_count=5000)
        self.assertIn("page nine hundred and ninety nine", phrases)

    def test_markup_triggers_are_listed_alone(self):
        self.assertLessEqual(set(cg.MARKUP_TRIGGERS), set(cg.grammar_phrases()))

    def test_colour_and_opacity_commands_carry_their_values(self):
        phrases = set(cg.grammar_phrases())
        self.assertIn("set highlight color to green", phrases)
        self.assertIn("opacity forty percent", phrases)
        self.assertIn("opacity one hundred", phrases)

    def test_every_phrase_parses_to_a_command_or_is_a_markup_trigger(self):
        # Which also means no page word is in here: a bare page word is
        # neither a command nor a trigger.
        for phrase in cg.grammar_phrases(page_count=30):
            with self.subTest(phrase=phrase):
                self.assertTrue(cg.parse(phrase) is not None or cg.is_bare_highlight(phrase))


class MarkupTest(unittest.TestCase):
    def test_a_bare_trigger_opens_markup(self):
        for trigger in cg.MARKUP_TRIGGERS:
            with self.subTest(trigger=trigger):
                self.assertTrue(cg.opens_markup(trigger))

    def test_a_trigger_with_words_opens_markup(self):
        self.assertTrue(cg.opens_markup("underline the sentence fishing boats"))

    def test_fixed_commands_sharing_a_triggers_first_word_do_not(self):
        for text in ("highlight mode", "underline mode", "highlight color green", "next page", ""):
            with self.subTest(text=text):
                self.assertFalse(cg.opens_markup(text))

    def test_markup_grammar_has_triggers_colours_and_the_page_words(self):
        grammar = set(cg.markup_grammar(["fishing", "boats"]))
        self.assertLessEqual(set(cg.MARKUP_TRIGGERS), grammar)
        self.assertIn("in green", grammar)
        self.assertLessEqual({"fishing", "boats"}, grammar)
        self.assertNotIn("next page", grammar)


class RouterGrammarTest(unittest.TestCase):
    def test_every_context_has_a_grammar(self):
        for context in router.CONTEXTS:
            with self.subTest(context=context):
                self.assertTrue(router.grammar_for(context))

    def test_every_phrase_resolves_on_its_own_screen(self):
        for context in router.CONTEXTS:
            if context == router.DICTATION:
                continue  # open vocabulary: its phrases are never the grammar
            for phrase in router.grammar_for(context, page_count=20):
                if cg.is_bare_highlight(phrase):
                    continue  # completed by the markup pass
                with self.subTest(context=context, phrase=phrase):
                    self.assertIsNotNone(router.resolve(context, phrase)["command"])

    def test_globals_are_heard_everywhere_they_are_allowed(self):
        self.assertIn("go home", router.grammar_for(router.SETTINGS))
        self.assertNotIn("go home", router.grammar_for(router.OVERWRITE_CONFIRM))

    def test_numbered_rows_are_phrases_where_rows_are_picked(self):
        self.assertIn("open number twelve", router.grammar_for(router.HOME))
        self.assertIn("twelve", router.grammar_for(router.OPEN_DIALOG))
        self.assertNotIn("twelve", router.grammar_for(router.SETTINGS))

    def test_row_numbers_run_as_far_as_a_number_can_be_said(self):
        # A folder can hold hundreds of entries, and the dialogs' number
        # reader takes any of them: the grammar must not stop short of it.
        grammar = router.grammar_for(router.OPEN_DIALOG)
        self.assertIn("two hundred and fifty", grammar)
        self.assertIn("nine hundred ninety nine", grammar)
        self.assertEqual(router.resolve(router.OPEN_DIALOG, "two hundred and fifty")["command"]["index"], 250)

    def test_page_numbers_follow_the_document(self):
        self.assertIn("go to page forty", router.grammar_for(router.READING, page_count=40))
        self.assertNotIn("go to page forty", router.grammar_for(router.READING, page_count=39))


class _Recognizer:
    """A `KaldiRecognizer` stand-in returning scripted alternatives."""

    def __init__(self, grammar, texts):
        self.grammar = grammar
        self.fed = bytearray()
        self._texts = texts

    def AcceptWaveform(self, data):  # noqa: N802 - Vosk's name
        self.fed += data
        return False

    def Result(self):  # noqa: N802
        return json.dumps({"text": ""})

    def FinalResult(self):  # noqa: N802
        return json.dumps({"alternatives": [{"text": t} for t in self._texts]})


class MarkupPassTest(unittest.TestCase):
    """The engine's second decode, with the recognizer scripted: what is
    tested is when it runs and what it hands back, not Vosk."""

    AUDIO = b"\x01\x02" * ve.BLOCK_SIZE * 3

    def setUp(self):
        self.engine = ve.VoiceEngine()
        self.built = []

        def new_recognizer(vocabulary=None, alternatives=0):
            grammar = self.engine._vocabulary if vocabulary is None else vocabulary
            recognizer = _Recognizer(grammar, ["highlight fishing boats", "highlight fishing"])
            self.built.append(recognizer)
            return recognizer

        patcher = mock.patch.object(self.engine, "_new_recognizer", side_effect=new_recognizer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine._session_audio = bytearray(self.AUDIO)

    def test_a_trigger_is_decoded_again_against_the_page(self):
        self.engine.set_markup_vocabulary(cg.markup_grammar(["fishing", "boats"]))
        text, alternatives = self.engine._markup_pass("highlight", [])
        self.assertEqual(text, "highlight fishing boats")
        self.assertEqual(alternatives, ["highlight fishing"])
        self.assertEqual(bytes(self.built[0].fed), self.AUDIO)
        self.assertIn("fishing", self.built[0].grammar)

    def test_nothing_on_screen_means_no_second_pass(self):
        self.engine.set_markup_vocabulary(None)
        self.assertEqual(self.engine._markup_pass("highlight", []), ("highlight", []))
        self.assertEqual(self.built, [])

    def test_a_fixed_command_is_not_decoded_again(self):
        self.engine.set_markup_vocabulary(cg.markup_grammar(["fishing"]))
        self.assertEqual(self.engine._markup_pass("highlight mode", ["x"]), ("highlight mode", ["x"]))
        self.assertEqual(self.built, [])

    def test_a_second_pass_that_hears_nothing_keeps_the_first(self):
        self.engine.set_markup_vocabulary(cg.markup_grammar(["fishing"]))
        with mock.patch.object(ve, "_decode_all", return_value=("", [])):
            self.assertEqual(self.engine._markup_pass("highlight", []), ("highlight", []))

    def test_the_audio_is_used_once(self):
        self.engine.set_markup_vocabulary(cg.markup_grammar(["fishing"]))
        self.engine._markup_pass("highlight", [])
        self.assertEqual(self.engine._session_audio, bytearray())


class MarkupPassSafetyTest(unittest.TestCase):
    """Review findings: the second pass must never make things worse."""

    def setUp(self):
        self.engine = ve.VoiceEngine()
        self.engine.set_markup_vocabulary(cg.markup_grammar(["modern", "industry"]))
        self.engine._session_audio = bytearray(b"\x00\x00" * ve.BLOCK_SIZE)

    def _second_pass_hears(self, text: str):
        return mock.patch.object(ve, "_decode_all", return_value=(text, []))

    def test_a_second_pass_that_loses_the_trigger_is_ignored(self):
        with mock.patch.object(self.engine, "_new_recognizer"), self._second_pass_hears("modern industry"):
            self.assertEqual(self.engine._markup_pass("highlight", []), ("highlight", []))

    def test_a_fixed_command_with_unknown_words_after_it_is_decoded_again(self):
        # "highlight modern industry" can come back from the command grammar
        # as "highlight mode [unk]": the [unk] says more was said.
        self.engine._heard_unknown = True
        with mock.patch.object(self.engine, "_new_recognizer"), \
                self._second_pass_hears("highlight modern industry"):
            text, _ = self.engine._markup_pass("highlight mode", [])
        self.assertEqual(text, "highlight modern industry")

    def test_a_clean_fixed_command_is_not_decoded_again(self):
        self.engine._heard_unknown = False
        with mock.patch.object(self.engine, "_new_recognizer") as build:
            self.assertEqual(self.engine._markup_pass("highlight mode", []), ("highlight mode", []))
        build.assert_not_called()

    def test_the_second_pass_can_still_hear_the_fixed_command(self):
        # So "highlight mode" said with a cough after it stays "highlight mode".
        self.assertIn("highlight mode", cg.markup_grammar([]))
        self.assertIn("highlight color green", cg.markup_grammar([]))

    def test_the_grammar_is_read_once(self):
        # A bridge thread clearing it mid-pass must not leave the pass
        # decoding against the command grammar instead.
        seen = []

        def build(vocabulary=None, alternatives=0):
            seen.append(vocabulary)
            return mock.Mock()

        def clear_then_decode(recognizer, audio):
            return "highlight modern", []

        with mock.patch.object(self.engine, "_new_recognizer", side_effect=build), \
                mock.patch.object(ve, "_decode_all", side_effect=clear_then_decode):
            self.engine._markup_pass("highlight", [])
        self.assertIsNotNone(seen[0])

    def test_skipping_the_pass_still_drops_the_audio(self):
        self.engine._markup_pass("next page", [])
        self.assertEqual(self.engine._session_audio, bytearray())


class MarkupThroughStopListeningTest(unittest.TestCase):
    """End to end through push-to-talk's own `stop_listening`."""

    def test_the_final_result_carries_the_second_pass(self):
        engine = ve.VoiceEngine()
        engine.set_markup_vocabulary(cg.markup_grammar(["fishing", "boats"]))
        first = mock.Mock(**{"FinalResult.return_value": json.dumps({"text": "highlight [unk]"})})
        engine._recognizer = first
        engine._listening = True
        engine._mode = ve.MODE_PUSH_TO_TALK
        engine._session_audio = bytearray(b"\x00\x00" * ve.BLOCK_SIZE)
        finals = []
        engine.subscribe(lambda p: finals.append(p) if p["final"] else None)

        with mock.patch.object(engine, "_new_recognizer"), \
                mock.patch.object(ve, "_decode_all", return_value=("highlight fishing boats", [])):
            result = engine.stop_listening()

        self.assertEqual(result["text"], "highlight fishing boats")
        self.assertEqual(finals[-1]["text"], "highlight fishing boats")


class VadFailureTest(unittest.TestCase):
    def test_a_vad_error_does_not_cost_the_recognizer_its_chunk(self):
        engine = ve.VoiceEngine()
        recognizer = mock.Mock(**{"AcceptWaveform.return_value": False,
                                  "PartialResult.return_value": '{"partial": ""}'})
        engine._recognizer = recognizer
        engine._mode = ve.MODE_COMMAND
        engine._command_deadline = float("inf")
        chunk = b"\x01\x00" * ve.BLOCK_SIZE
        engine._audio.put(chunk)
        engine._audio.put(None)
        with mock.patch.object(engine._frontend, "is_speech", side_effect=RuntimeError("onnx")), \
                self.assertLogs("lector.features.voice.engine", level="WARNING"):
            engine._consume()
        recognizer.AcceptWaveform.assert_called_once_with(chunk)


class WorkerQueueTest(unittest.TestCase):
    def test_a_worker_keeps_reading_the_queue_it_was_started_with(self):
        # Review finding: a worker that outlived a join timeout used to pick
        # up the next session's queue and feed its recognizer twice over.
        engine = ve.VoiceEngine()
        engine._recognizer = mock.Mock(**{"AcceptWaveform.return_value": False,
                                          "PartialResult.return_value": '{"partial": ""}'})
        engine._mode = ve.MODE_PUSH_TO_TALK
        old = engine._audio
        old.put(None)
        engine._audio = __import__("queue").Queue()  # the next session's
        engine._audio.put(b"\x00\x00")
        engine._consume(old)
        self.assertEqual(engine._audio.qsize(), 1)


class DecodeAllTest(unittest.TestCase):
    def test_utterances_vosk_closes_mid_stream_are_kept(self):
        recognizer = mock.Mock()
        recognizer.AcceptWaveform.side_effect = [True, False]
        recognizer.Result.return_value = json.dumps({"text": "highlight"})
        recognizer.FinalResult.return_value = json.dumps(
            {"alternatives": [{"text": "fishing boats"}, {"text": "fishing"}]}
        )
        text, alternatives = ve._decode_all(recognizer, b"\x00\x00" * ve.BLOCK_SIZE * 2)
        self.assertEqual(text, "highlight fishing boats")
        self.assertEqual(alternatives, ["fishing"])


class _Doc:
    def __init__(self, is_open: bool, page_count: int = 0):
        self.is_open = is_open
        self.page_count = page_count

    def ocr_status(self, page_index):
        return None

    def words_as_shown(self, page_index):
        return [mock.Mock(text="Fishing,", rect=mock.Mock(y0=10.0, y1=20.0))]


class VoiceScopeTest(unittest.TestCase):
    def _refresh(self, doc: _Doc, context: str) -> mock.Mock:
        voice = mock.Mock()
        scope = VoiceScope(mock.Mock(doc=doc, voice=voice))
        scope.context = context
        scope.viewport = [{"page_index": 0, "y0": 0.0, "y1": 100.0}]
        scope.refresh()
        return voice

    def test_the_reader_hears_phrases_and_marks_up_the_page(self):
        voice = self._refresh(_Doc(True, page_count=7), router.READING)
        grammar = voice.set_vocabulary.call_args.args[0]
        self.assertIn("go to page seven", grammar)
        self.assertNotIn("fishing", grammar)
        self.assertIn("fishing", voice.set_markup_vocabulary.call_args.args[0])

    def test_no_document_means_no_markup_pass(self):
        voice = self._refresh(_Doc(False), router.READING)
        voice.set_markup_vocabulary.assert_called_once_with(None)

    def test_other_screens_have_no_markup_pass(self):
        voice = self._refresh(_Doc(True, page_count=7), router.HOME)
        voice.set_markup_vocabulary.assert_called_once_with(None)

    def test_dictation_has_no_markup_pass(self):
        # Dictated into search with a document open: "highlighting
        # techniques" opens like a markup trigger, and a markup grammar left
        # over from the reader would decode it again as page words.
        voice = self._refresh(_Doc(True, page_count=7), router.DICTATION)
        voice.set_vocabulary.assert_called_once_with(None)
        voice.set_markup_vocabulary.assert_called_once_with(None)


if __name__ == "__main__":
    unittest.main()
