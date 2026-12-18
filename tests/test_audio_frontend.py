"""Tests for the capture path's voice-activity detection (Milestone 8.2).

`unittest` from the standard library, matching the rest of the suite. Run with:

    python -m unittest discover -s tests

The VAD is tested against the real model where one is available, skipping
otherwise - mirroring how `test_voice_engine.py` treats the Vosk model.

This module used to also cover gain normalization and spectral noise
suppression. Both were removed: they were applied to the audio Vosk
recognized, and distorted it (see CHANGELOG.md, "voice accuracy"). That Vosk
now hears the captured bytes unchanged is tested in `test_voice_engine.py`.
"""
import unittest
from unittest import mock

import numpy as np

import voice_support

from lector.features.voice import audio_frontend as af  # noqa: E402


def _tone(frequency: float, duration: float, amplitude: float = 0.5,
          sample_rate: int = 16000) -> np.ndarray:
    """A sine tone, for feeding something with real energy through the VAD
    without needing a recorded voice sample."""
    n = int(duration * sample_rate)
    t = np.arange(n) / sample_rate
    return (amplitude * np.sin(2 * np.pi * frequency * t)).astype(np.float32)


def _pcm16(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class PcmConversionTests(unittest.TestCase):
    def test_pcm16_to_float_scales_into_unit_range(self):
        chunk = np.array([32767, -32768], dtype="<i2").tobytes()
        samples = af._pcm16_to_float(chunk)
        self.assertAlmostEqual(float(samples[0]), 1.0, places=3)
        self.assertAlmostEqual(float(samples[1]), -1.0, places=3)

    def test_the_frontend_has_no_signal_processing_left(self):
        # Regression guard: nothing here may hand the recognizer altered
        # audio again, so the old stages must not quietly come back.
        for name in ("normalize_gain", "_float_to_pcm16"):
            self.assertFalse(hasattr(af, name), name)
        self.assertFalse(hasattr(af.AudioFrontend, "suppress_noise"))
        self.assertFalse(hasattr(af.AudioFrontend, "process"))


@unittest.skipUnless(voice_support.vad_model_available(), voice_support.VAD_SKIP_REASON)
class SileroVADTests(unittest.TestCase):
    def setUp(self):
        self.vad = af.SileroVAD(model_path=voice_support.VAD_MODEL_PATH)

    def test_is_available_when_the_model_exists(self):
        self.assertTrue(self.vad.is_available())

    def test_silence_is_not_speech(self):
        silence = np.zeros(af.VAD_WINDOW_SAMPLES * 4, dtype=np.float32)
        self.assertFalse(self.vad.is_speech(silence))

    def test_speech_probabilities_returns_one_score_per_window(self):
        samples = np.zeros(af.VAD_WINDOW_SAMPLES * 3, dtype=np.float32)
        probs = self.vad.speech_probabilities(samples)
        self.assertEqual(len(probs), 3)

    def test_a_short_partial_window_is_still_scored(self):
        samples = np.zeros(af.VAD_WINDOW_SAMPLES // 2, dtype=np.float32)
        probs = self.vad.speech_probabilities(samples)
        self.assertEqual(len(probs), 1)

    def test_reset_clears_streaming_state(self):
        self.vad.is_speech(np.ones(af.VAD_WINDOW_SAMPLES, dtype=np.float32) * 0.5)
        self.vad.reset()
        self.assertTrue(np.array_equal(self.vad._state, np.zeros(af.VAD_STATE_SHAPE, dtype=np.float32)))
        self.assertTrue(np.array_equal(
            self.vad._context, np.zeros(af.VAD_CONTEXT_SAMPLES, dtype=np.float32)
        ))


class SileroVADMissingModelTests(unittest.TestCase):
    """A missing VAD model must degrade quietly, exactly like a missing Vosk
    model does elsewhere in this engine - voice is an accelerator
    (docs/PRD.md), and its absence must not take audio preprocessing down."""

    def setUp(self):
        self.vad = af.SileroVAD(model_path="no-such-vad-model.onnx")

    def test_is_available_is_false(self):
        self.assertFalse(self.vad.is_available())

    def test_speech_probabilities_returns_empty_rather_than_raising(self):
        samples = np.ones(af.VAD_WINDOW_SAMPLES, dtype=np.float32)
        self.assertEqual(self.vad.speech_probabilities(samples), [])

    def test_is_speech_is_false_rather_than_raising(self):
        samples = np.ones(af.VAD_WINDOW_SAMPLES, dtype=np.float32)
        self.assertFalse(self.vad.is_speech(samples))


class AudioFrontendTests(unittest.TestCase):
    def setUp(self):
        self.frontend = af.AudioFrontend()

    def test_silence_is_not_speech(self):
        self.assertFalse(self.frontend.is_speech(b"\x00\x00" * af.VAD_WINDOW_SAMPLES))

    def test_the_vad_sees_the_chunk_as_floats_at_its_captured_level(self):
        # No gain: a quiet chunk reaches the VAD as quiet as it was captured.
        quiet = _tone(440, 0.05, amplitude=0.01)
        with mock.patch.object(self.frontend._vad, "is_speech", return_value=False) as vad:
            self.frontend.is_speech(_pcm16(quiet))
        seen = vad.call_args.args[0]
        self.assertAlmostEqual(float(np.max(np.abs(seen))), 0.01, delta=0.001)

    def test_reset_delegates_to_the_vad(self):
        with mock.patch.object(self.frontend._vad, "reset") as mock_reset:
            self.frontend.reset()
        mock_reset.assert_called_once()


if __name__ == "__main__":
    unittest.main()
