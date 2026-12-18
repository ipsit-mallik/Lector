"""Shared setup for the voice tests: where `src` is, and where a real speech
model can be found.

Both voice test modules need the same two things, and they need them to agree,
so they live here rather than being copied.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lector.features.voice import audio_frontend as af  # noqa: E402
from lector.features.voice import engine as ve  # noqa: E402
from lector.features.voice import model_identity  # noqa: E402

# `engine.MODEL_DIR` is derived from the installed package's own location,
# which is right for the app and wrong for a checkout that borrows an already
# downloaded model: a git worktree's `assets/vosk_model/` holds nothing but the
# placeholder file. Pointing LECTOR_VOSK_MODEL at a real model lets the
# recognizer tests run there instead of silently skipping.
MODEL_DIR = Path(os.environ.get("LECTOR_VOSK_MODEL") or ve.MODEL_DIR)

SKIP_REASON = (
    "no loadable speech model - run: python scripts/fetch_vosk_model.py, or "
    "set LECTOR_VOSK_MODEL to an existing one"
)

# Same idea as MODEL_DIR above, for the (much smaller) VAD model: a checkout
# that has not run `scripts/fetch_vad_model.py` can still point
# LECTOR_VAD_MODEL at one it already has.
VAD_MODEL_PATH = Path(os.environ.get("LECTOR_VAD_MODEL") or af.VAD_MODEL_PATH)

VAD_SKIP_REASON = (
    "no loadable VAD model - run: python scripts/fetch_vad_model.py, or "
    "set LECTOR_VAD_MODEL to an existing one"
)


def fake_installed_model(model_dir: Path) -> Path:
    """A folder that passes `model_identity.check` without being a loadable
    model: the parts, the fetch script's marker, and an `am/final.mdl` of the
    pinned size (a sparse file, so it costs no disk). For tests that need the
    engine to believe a model is installed and then do something else."""
    for part in model_identity.MODEL_PARTS:
        (model_dir / part).mkdir(parents=True, exist_ok=True)
    (model_dir / model_identity.MARKER_NAME).write_text(model_identity.MODEL_NAME, encoding="utf-8")
    with open(model_dir / model_identity.IDENTITY_FILE, "wb") as f:
        f.truncate(model_identity.LGRAPH.identity_size)
    return model_dir


def engine(**kwargs) -> ve.VoiceEngine:
    """A VoiceEngine pointed at whatever model this run should use."""
    kwargs.setdefault("model_dir", MODEL_DIR)
    return ve.VoiceEngine(**kwargs)


def model_available() -> bool:
    """Whether a model can actually be *loaded*.

    Deliberately stronger than `status()["available"]`, which only checks that
    the directory is non-empty: a checkout carrying just the placeholder file
    passes that cheap check and then fails inside Vosk, which would turn a
    skip into a confusing pile of errors.
    """
    return engine()._ensure_model()


def vad_model_available() -> bool:
    """Whether the Silero VAD ONNX model can actually be loaded.

    Mirrors `model_available()`'s reasoning: a directory or file existing is
    not the same as `onnxruntime` being able to load it.
    """
    return af.SileroVAD(model_path=VAD_MODEL_PATH)._ensure_session()
