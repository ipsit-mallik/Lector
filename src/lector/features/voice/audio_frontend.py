"""Voice-activity detection for the capture path (`engine.py`).

Milestone 8.2 added this as a three-stage front-end - spectral noise
suppression, per-chunk gain normalization, then VAD - whose output replaced
the audio Vosk recognized. The first two stages were removed after measuring
them (`scripts/eval_voice.py`, see CHANGELOG.md): subtracting a noise floor
seeded from whatever the first chunk held, and rescaling every 125 ms by up
to 8x, distorted exactly the features and the online level adaptation Vosk
relies on, and recognition was better without either. Vosk now hears the
captured bytes unchanged.

What is left is the one stage whose answer is used:

* **Voice-activity detection** - Silero VAD answers "is this chunk speech"
  per `VAD_WINDOW_SAMPLES`, on its own float copy of the chunk at its
  captured level. `engine.py` uses it only to close the post-wake command
  window on trailing silence rather than always waiting out the full
  `wake.COMMAND_WINDOW_SECONDS`.

Deliberately does not depend on the `silero-vad` PyPI package, which pulls in
`torch` and `torchaudio` - hundreds of MB - for what is, at inference time, a
small ONNX graph. `onnxruntime` runs the same model in a few MB, which matches
how `engine.py` already treats Vosk: a small runtime plus a fetched/bundled
model file (`scripts/fetch_vad_model.py`), not a full ML framework. The
inference math below (context window, state shape, input/output names)
mirrors the `OnnxWrapper` class the `silero-vad` package itself uses
internally, so it stays compatible with the model file that script fetches.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

# .../<repo>/src/lector/features/voice/audio_frontend.py -> .../<repo>/assets
ASSETS_DIR = Path(__file__).resolve().parents[4] / "assets"
VAD_MODEL_PATH = ASSETS_DIR / "silero_vad.onnx"

# Silero VAD's fixed window/context sizes at 16 kHz - not configurable, the
# model was trained on exactly this framing.
VAD_WINDOW_SAMPLES = 512
VAD_CONTEXT_SAMPLES = 64
VAD_STATE_SHAPE = (2, 1, 128)
VAD_DEFAULT_THRESHOLD = 0.5

def _pcm16_to_float(chunk: bytes) -> np.ndarray:
    """Raw little-endian int16 PCM bytes -> float32 samples in [-1, 1]."""
    ints = np.frombuffer(chunk, dtype="<i2")
    return ints.astype(np.float32) / 32768.0


class SileroVAD:
    """Streaming wrapper around the Silero VAD ONNX model.

    Mirrors `VoiceEngine`'s treatment of the Vosk model: a missing model file
    is a supported state, not a crash - voice is an accelerator
    (`docs/PRD.md`), and its absence must not take listening down
    with it. `speech_probabilities()` simply returns no results when the
    model cannot be loaded, which `is_speech()` then reads as "not speech"
    rather than raising.
    """

    def __init__(self, model_path: Path | None = None, sample_rate: int = 16000):
        self._model_path = Path(model_path) if model_path else VAD_MODEL_PATH
        self._sample_rate = sample_rate
        self._session = None
        self._load_error: str | None = None
        self.reset()

    def reset(self) -> None:
        """Clear streaming state. Call between unrelated audio sessions -
        carrying one session's trailing context into the next would let its
        last samples bias the very first window of the next."""
        self._state = np.zeros(VAD_STATE_SHAPE, dtype=np.float32)
        self._context = np.zeros(VAD_CONTEXT_SAMPLES, dtype=np.float32)

    def is_available(self) -> bool:
        return self._session is not None or (
            self._load_error is None and self._model_path.exists()
        )

    def _ensure_session(self) -> bool:
        if self._session is not None:
            return True
        if self._load_error is not None:
            return False
        if not self._model_path.exists():
            log.warning(
                "No VAD model at %s. Run: python scripts/fetch_vad_model.py", self._model_path
            )
            self._load_error = "No VAD model installed."
            return False
        try:
            import onnxruntime

            opts = onnxruntime.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1
            self._session = onnxruntime.InferenceSession(
                str(self._model_path), sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
        except Exception:
            log.exception("Could not load the VAD model")
            self._load_error = "The VAD model couldn't be loaded."
            return False
        return True

    def speech_probabilities(self, samples: np.ndarray) -> list[float]:
        """Per-`VAD_WINDOW_SAMPLES`-window speech probability across
        `samples`. The final partial window is zero-padded rather than
        dropped, so a short chunk still gets an answer. Returns an empty
        list if the model is unavailable."""
        if not self._ensure_session():
            return []
        probs = []
        for start in range(0, len(samples), VAD_WINDOW_SAMPLES):
            window = samples[start:start + VAD_WINDOW_SAMPLES]
            if len(window) < VAD_WINDOW_SAMPLES:
                window = np.pad(window, (0, VAD_WINDOW_SAMPLES - len(window)))
            probs.append(self._infer(window))
        return probs

    def _infer(self, window: np.ndarray) -> float:
        model_input = np.concatenate([self._context, window]).astype(np.float32)
        model_input = model_input[np.newaxis, :]
        ort_inputs = {
            "input": model_input,
            "state": self._state,
            "sr": np.array(self._sample_rate, dtype=np.int64),
        }
        out, state = self._session.run(None, ort_inputs)
        self._state = state
        self._context = window[-VAD_CONTEXT_SAMPLES:]
        return float(out[0][0])

    def is_speech(self, samples: np.ndarray, threshold: float = VAD_DEFAULT_THRESHOLD) -> bool:
        """Whether any window in `samples` scores as speech. A chunk this
        short (125 ms in `engine.py`) is treated as one unit rather than
        reporting per-window, since the caller only needs a single decision
        per chunk to gate endpointing."""
        return any(p >= threshold for p in self.speech_probabilities(samples))


class AudioFrontend:
    """Voice-activity detection over a copy of each captured chunk.

    Never changes what the recognizer hears: `is_speech()` reads the chunk
    and returns a decision, nothing else. `reset()` between listening
    sessions clears the VAD's streaming state, so one utterance's trailing
    context does not bias the next one's first window.
    """

    def __init__(self, vad: SileroVAD | None = None):
        self._vad = vad if vad is not None else SileroVAD()

    def reset(self) -> None:
        self._vad.reset()

    def is_speech(self, chunk: bytes) -> bool:
        """Whether one raw PCM chunk (16-bit little-endian mono) holds speech."""
        return self._vad.is_speech(_pcm16_to_float(chunk))
