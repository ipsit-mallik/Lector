"""Which speech model Lector expects, and whether the one on disk is it.

The model folder (`assets/vosk_model/`) is filled by
`scripts/fetch_vosk_model.py` in a working copy, and at packaging time in a
build. Before this check existed, "installed" meant "has `am/`, `conf/` and
`graph/`", which every Vosk model has: an older, much smaller model fetched
before the switch to this one went on being used, with nothing saying so,
while recognition was judged as if the right model were loaded.

So a model is only Lector's model if:

* the fetch script's **marker file** names it (`MARKER_NAME`, holding
  `MODEL_NAME`), and
* its acoustic model, **`am/final.mdl`**, has the size of the pinned one.

Both are a stat and a tiny read, cheap enough for `VoiceEngine.status()`,
which runs on a bridge call and must not take seconds. The fetch script
additionally checks `final.mdl`'s SHA-256 (`ModelSpec.identity_sha256`),
which reads 74 MB and so is only done there.

The app uses `LGRAPH` only. `SMALL`, the model it replaced, is pinned the
same way so `scripts/eval_voice.py --model small` can measure the two side by
side; it lives in a folder of its own and the app never loads it.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MARKER_NAME = "LECTOR_MODEL_ID"
IDENTITY_FILE = "am/final.mdl"


@dataclass(frozen=True)
class ModelSpec:
    """One pinned model: the name its marker holds, the folder under
    `assets/` it is installed in, and its acoustic model's size and hash."""

    name: str
    folder: str
    identity_size: int
    identity_sha256: str


LGRAPH = ModelSpec(
    name="vosk-model-en-us-0.22-lgraph",
    folder="vosk_model",
    identity_size=73728293,
    identity_sha256="c8586dfa7f571b8b01bac8217ef96493690c65aa512b72e6ce5acde39c262afe",
)
SMALL = ModelSpec(
    name="vosk-model-small-en-us-0.15",
    folder="vosk_model_small",
    identity_size=15962575,
    identity_sha256="75370a0137f9daf8f469dedd7daa4513ae7a621f03240c6e512e2b50b656a7b6",
)
# The developer tools' names for them (`--model lgraph|small`).
PRESETS: dict[str, ModelSpec] = {"lgraph": LGRAPH, "small": SMALL}

MODEL_NAME = LGRAPH.name  # the app's model

# Every Vosk model directory has these.
MODEL_PARTS = ("am", "conf", "graph")

INSTALLED = "installed"
MISSING = "missing"
WRONG = "wrong"


def check(model_dir: Path, spec: ModelSpec | None = None) -> str:
    """`INSTALLED`, `MISSING` (no model at all: an empty folder, or only the
    `.gitkeep` that keeps it in git), or `WRONG` (a Vosk model, but not
    `spec`, which defaults to the app's `LGRAPH`). Raises `OSError` if the
    folder cannot be read, which callers report differently from either."""
    spec = spec or LGRAPH
    if not all((model_dir / part).is_dir() for part in MODEL_PARTS):
        return MISSING
    marker = model_dir / MARKER_NAME
    if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != spec.name:
        return WRONG
    identity = model_dir / IDENTITY_FILE
    if not identity.is_file() or identity.stat().st_size != spec.identity_size:
        return WRONG
    return INSTALLED


def describe(model_dir: Path) -> str:
    """What the model on disk says it is, for the log: its README's first line
    (every Vosk model ships one), or "unknown"."""
    readme = model_dir / "README"
    try:
        first = readme.read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return "unknown"
    return first.strip()
