"""Download an offline Vosk speech model into `assets/`.

    python scripts/fetch_vosk_model.py                 # the app's model
    python scripts/fetch_vosk_model.py --model small   # for comparison only

`lgraph` (the default) is the app's model, installed in `assets/vosk_model/`:
~125 MB zipped / ~205 MB unpacked, so it is gitignored rather than committed
(see `.gitignore`) — `docs/ARCHITECTURE.md` calls it a "bundled" model, which
it is at *packaging* time; for a working copy it is fetched once by this
script. Run it after cloning.

`small` is vosk-model-small-en-us-0.15, the model lgraph replaced, installed
in a folder of its own (`assets/vosk_model_small/`) so `scripts/eval_voice.py
--model small` can measure the two side by side. The app never loads it.

Re-running is a no-op if the model is already in place; pass --force to
re-download. `--archive FILE` installs from a copy of the archive already on
disk instead of downloading it (a machine without network access); it is
checked against the same pinned SHA-256.

"Already in place" means *that* model (`model_identity`): the script writes a
marker file naming it, and checks `am/final.mdl` against a pinned SHA-256. Any
other model in the folder is removed and replaced, not left to be loaded by
mistake.

Developer tooling: the app itself never downloads anything. Builds bundle
the model at packaging time (docs/TECH_STACK.md).
"""
import argparse
import hashlib
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lector.features.voice import model_identity  # noqa: E402

# Vosk's native code parses the model, so an archive is only unpacked if it is
# exactly the file pinned here. alphacephei.com publishes no hashes; these are
# the SHA-256s of the archives as downloaded from it over HTTPS on the dates
# given.
MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-en-us-0.22-lgraph.zip"
# Downloaded 2026-10-26.
MODEL_SHA256 = "d9838b4aaa82a75c4a17f5aca300eaca129aaab2a7cbf951bafbb500eb9c4334"
SMALL_MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"
# Downloaded 2026-12-13.
SMALL_MODEL_SHA256 = "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498"
ASSETS = Path(__file__).resolve().parents[1] / "assets"
DEFAULT_MODEL = "lgraph"

# vosk-model-small-en-us-0.15 (the original choice here) turned out too small
# to reliably transcribe real speech - Milestone 8.12 diagnosed this by first
# confirming the audio pipeline (VAD, endpointing, chunk-feeding) was already
# sound, which left the acoustic model itself as the bottleneck. The lgraph
# model is the next tier up: still built around a lexicon/graph small enough
# to run on-device without a GPU, at ~205 MB unpacked rather than the small
# model's ~68 MB, and well short of the full vosk-model-en-us-0.22's ~1.8 GB -
# docs/TECH_STACK.md still constrains Vosk to a fixed command grammar, not
# general transcription, so that full model's extra accuracy on open-ended
# speech still buys nothing here.


# Kept in git so `assets/vosk_model/` exists in a fresh clone; never removed.
GITKEEP = ".gitkeep"
# How long the download may wait on the server for any one read. A truncated
# download is caught by the SHA-256; this stops a stalled one hanging forever.
DOWNLOAD_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Download:
    spec: model_identity.ModelSpec
    url: str
    sha256: str


def downloads() -> dict[str, Download]:
    """The presets, read when called so a test can pin its own."""
    return {
        "lgraph": Download(model_identity.LGRAPH, MODEL_URL, MODEL_SHA256),
        "small": Download(model_identity.SMALL, SMALL_MODEL_URL, SMALL_MODEL_SHA256),
    }


def destination(model: str = DEFAULT_MODEL) -> Path:
    return ASSETS / downloads()[model].spec.folder


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def is_installed(dest: Path, spec: model_identity.ModelSpec | None = None) -> bool:
    """`spec` (the app's model unless given), verified: the marker and size
    (`model_identity.check`), then the acoustic model's SHA-256."""
    spec = spec or model_identity.LGRAPH
    if model_identity.check(dest, spec) != model_identity.INSTALLED:
        return False
    return _sha256(dest / model_identity.IDENTITY_FILE) == spec.identity_sha256


def _report(done: int, total: int) -> None:
    if total <= 0:
        return
    pct = done * 100 // total
    print(f"\r  {pct:3d}%  ({done // 1024 // 1024} / {total // 1024 // 1024} MB)", end="")


def _download(url: str, archive: Path) -> None:
    print(f"Downloading {url}")
    with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response, open(archive, "wb") as out:
        total = int(response.headers.get("Content-Length", 0))
        done = 0
        while chunk := response.read(1024 * 256):
            out.write(chunk)
            done += len(chunk)
            _report(done, total)
    print()


def _staging(dest: Path, suffix: str) -> Path:
    """A sibling of `dest` on the same volume, so swapping it in is a rename."""
    return dest.with_name(f".{dest.name}.{suffix}")


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _install(archive: Path, dest: Path, download: Download) -> None:
    """Unpack and verify the model beside `dest`, then swap it in.

    The old model stays untouched until the new one has passed its identity
    check, and the swap itself is two renames, so an install that fails or is
    interrupted leaves the previous model working. Everything in the old
    folder goes, not just `am/conf/graph`: models differ in their other
    folders (`ivector/`). The tracked `.gitkeep` is carried across.
    """
    if _sha256(archive) != download.sha256:
        raise RuntimeError("the archive does not match the pinned SHA-256; nothing was installed")
    dest.parent.mkdir(parents=True, exist_ok=True)
    unzipped, new, old = (_staging(dest, s) for s in ("unzip", "new", "old"))
    _recover_aside(dest, old)
    for leftover in (unzipped, new, old):
        _remove(leftover)
    try:
        print("Extracting...")
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(unzipped)
        # The archive wraps everything in a single versioned directory; flatten
        # it so the app's model path stays stable across model versions.
        roots = [child for child in unzipped.iterdir() if child.is_dir()]
        (roots[0] if len(roots) == 1 else unzipped).rename(new)
        if (dest / GITKEEP).exists():
            (new / GITKEEP).touch()
        (new / model_identity.MARKER_NAME).write_text(download.spec.name + "\n", encoding="utf-8")
        if not is_installed(new, download.spec):
            raise RuntimeError("the unpacked model failed its identity check; the old one was kept")
        if dest.exists():
            dest.rename(old)
        try:
            new.rename(dest)
        except BaseException:
            # Ctrl-C included: between the two renames there is no model at
            # `dest`, and the old one is the only one there is.
            _recover_aside(dest, old)
            raise
    finally:
        _remove(unzipped)
        _remove(new)
        # Only once the old model is no longer the only copy: if putting it
        # back failed, it stays aside for the next run to recover.
        if dest.exists():
            _remove(old)


def _recover_aside(dest: Path, old: Path) -> None:
    """Put a model moved aside by an install that never finished back at
    `dest`, if nothing has taken its place: a run killed between the two
    renames of the swap leaves it there and no model at `dest`."""
    if old.exists() and not dest.exists():
        old.rename(dest)
        print(f"Restored the previous model from {old.name}")


def fetch(force: bool = False, archive: Path | None = None, model: str = DEFAULT_MODEL) -> Path:
    download = downloads()[model]
    dest = destination(model)
    if is_installed(dest, download.spec) and not force:
        print(f"{download.spec.name} already present at {dest} - nothing to do.")
        if archive is not None:
            print(f"{archive} was not used; add --force to reinstall from it.")
        return dest
    if archive is not None:
        _install(archive, dest, download)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            downloaded = Path(tmp) / "model.zip"
            _download(download.url, downloaded)
            _install(downloaded, dest, download)
    print(f"{download.spec.name} installed at {dest}")
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", choices=sorted(downloads()), default=DEFAULT_MODEL,
                        help="lgraph: the app's model (default); small: for comparison only")
    parser.add_argument("--force", action="store_true", help="re-download even if present")
    parser.add_argument("--archive", type=Path, help="install from this already-downloaded archive")
    args = parser.parse_args()
    try:
        fetch(force=args.force, archive=args.archive, model=args.model)
    except Exception as exc:
        print(f"Failed to fetch the Vosk model: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
