"""The voice path never touches the network (docs/TECH_STACK.md: offline and
free only; models are bundled, never downloaded at run time).

Two checks:

* **Vosk is always given a model path.** `vosk.Model()` without one looks a
  model up by name and downloads it; the engine must never take that route.
* **The real path, run with the network refused.** In a subprocess with
  `scripts/offline_guard.py` installed (an audit hook that raises on any
  non-loopback connection or name lookup, including inside Vosk's own
  wrapper), the engine loads the real model, builds every screen's grammar,
  and decodes recorded speech through push-to-talk and the markup pass.

Run with:

    python -m unittest discover -s tests
"""
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import voice_support

from lector.features.voice import engine as ve  # noqa: E402
from lector.features.voice import model_identity  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


class ModelPathTests(unittest.TestCase):
    def test_vosk_is_given_the_model_folder_never_a_name_to_download(self):
        tmp = tempfile.TemporaryDirectory(prefix="lector-model-")
        self.addCleanup(tmp.cleanup)
        model_dir = voice_support.fake_installed_model(Path(tmp.name)).resolve()
        fake_vosk = mock.Mock()
        engine = ve.VoiceEngine(model_dir=model_dir)

        with mock.patch.dict(sys.modules, {"vosk": fake_vosk}), mock.patch.dict(ve._MODEL_CACHE, clear=True):
            self.assertTrue(engine._ensure_model())

        args, kwargs = fake_vosk.Model.call_args
        self.assertEqual(args, (str(model_dir),))
        self.assertEqual(kwargs, {})


_SCRIPT = textwrap.dedent('''
    import socket, sys, time, types, wave
    sys.path[:0] = [{scripts!r}, {src!r}]
    import offline_guard
    offline_guard.install()

    # Positive control: the guard really refuses the network.
    try:
        socket.create_connection(("192.0.2.1", 53), timeout=1)
    except offline_guard.NetworkUsed:
        print("guard refused")
    offline_guard.attempts.clear()

    from lector.features.voice import command_grammar, router
    from lector.features.voice import engine as ve

    class Stream:
        pcm = b""
        def __init__(self, samplerate, blocksize, dtype, channels, callback):
            self.callback, self.step = callback, blocksize * 2
        def start(self):
            for i in range(0, len(self.pcm), self.step):
                block = self.pcm[i:i + self.step]
                self.callback(block, len(block) // 2, None, None)
        def stop(self): pass
        def close(self): pass
    sys.modules["sounddevice"] = types.SimpleNamespace(RawInputStream=Stream)

    second_decodes = []
    real_decode_all = ve._decode_all
    def counting_decode_all(recognizer, audio):
        result = real_decode_all(recognizer, audio)
        second_decodes.append(result[0])
        return result
    ve._decode_all = counting_decode_all

    engine = ve.VoiceEngine(model_dir={model!r})
    assert engine._ensure_model(), engine.status()
    for context in router.CONTEXTS:
        if context != router.DICTATION:
            engine.set_vocabulary(router.grammar_for(context, page_count=50))
            engine._new_recognizer()
    engine.set_vocabulary(router.grammar_for(router.READING, page_count=50))
    engine.set_markup_vocabulary(command_grammar.markup_grammar(["reading", "aloud", "page"]))
    finals = []
    engine.subscribe(lambda p: finals.append(p) if p["final"] else None)
    pcm = b""
    for name in {wavs!r}:
        with wave.open(name) as w:
            Stream.pcm = w.readframes(w.getnframes())
        pcm = pcm or Stream.pcm
        engine.start_listening()
        deadline = time.monotonic() + 30
        while not engine._audio.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        engine.stop_listening()
    # No fixture says "highlight ...", so run the markup pass itself on
    # recorded speech: it builds the page-word grammar and decodes again.
    engine._session_audio = bytearray(pcm)
    engine._markup_pass("highlight", [])
    print("decoded", len(finals), "markup passes", len(second_decodes),
          "attempts", len(offline_guard.attempts))
    sys.exit(1 if offline_guard.attempts else 0)
''')


class GuardEventTests(unittest.TestCase):
    """Which audit events the guard refuses, checked by calling its hook
    directly: installing it would refuse the network to this whole process."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        import offline_guard

        self.guard = offline_guard
        self.addCleanup(offline_guard.attempts.clear)

    def test_a_reverse_lookup_is_refused(self):
        with self.assertRaises(self.guard.NetworkUsed):
            self.guard._hook("socket.getnameinfo", (("8.8.8.8", 53), 0))

    def test_a_reverse_lookup_of_loopback_is_allowed(self):
        self.guard._hook("socket.getnameinfo", (("127.0.0.1", 53), 0))

    def test_sendmsg_to_the_network_is_refused(self):
        with self.assertRaises(self.guard.NetworkUsed):
            self.guard._hook("socket.sendmsg", (object(), ("192.0.2.1", 53)))

    def test_sendmsg_on_a_connected_socket_names_no_address(self):
        # No address: the socket was connected, and `socket.connect` was the
        # event that had to be refused.
        self.guard._hook("socket.sendmsg", (object(), None))


@unittest.skipUnless(
    model_identity.check(voice_support.MODEL_DIR) == model_identity.INSTALLED, voice_support.SKIP_REASON
)
class OfflineVoicePathTests(unittest.TestCase):
    def test_the_voice_path_runs_with_the_network_refused(self):
        wavs = [str(p) for p in sorted(FIXTURES.glob("*.wav"))]
        self.assertTrue(wavs, "no speech fixtures")
        script = _SCRIPT.format(scripts=str(ROOT / "scripts"), src=str(ROOT / "src"),
                                model=str(voice_support.MODEL_DIR), wavs=wavs)
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("guard refused", result.stdout)
        match = re.search(r"decoded (\d+) markup passes (\d+) attempts (\d+)", result.stdout)
        self.assertIsNotNone(match, result.stdout)
        decoded, passes, attempts = map(int, match.groups())
        self.assertEqual(decoded, len(wavs))
        self.assertGreaterEqual(passes, 1)  # at least the one run on purpose
        self.assertEqual(attempts, 0)


if __name__ == "__main__":
    unittest.main()
