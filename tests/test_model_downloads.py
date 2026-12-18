"""The model downloads in scripts/ install only the exact files they were
pinned to.

Each file is fed to native code (Tesseract, onnxruntime, Vosk), so each script
names one release, not a moving branch or "whatever PyPI calls latest", and
checks the download against a SHA-256 written there before anything is
installed. A download that doesn't match leaves nothing behind.

No network: `urlopen` is replaced with one that serves bytes made here.
"""

import dataclasses
import hashlib
import importlib.util
import io
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_script_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Response(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


def _serving(data: bytes):
    return mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: _Response(data))


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


class _Download:
    """Mixed into each script's test case below."""

    SCRIPT = ""
    HASH_NAME = ""

    def setUp(self):
        self.script = _load(self.SCRIPT)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assets = Path(tmp.name) / "assets"
        self.dest = self.assets / self.script.DEST.name
        self._patch(mock.patch.object(self.script, "DEST", self.dest))
        self._patch(mock.patch("builtins.print"))

    def _patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_download_that_does_not_match_the_pinned_hash_installs_nothing(self):
        with _serving(self.download()):
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                self.script.fetch(force=True)
        self.assertFalse(self.installed())

    def test_the_pinned_file_is_installed(self):
        data = self.download()
        with _serving(data), mock.patch.object(self.script, self.HASH_NAME, hashlib.sha256(data).hexdigest()):
            self.script.fetch(force=True)
        self.assertTrue(self.installed())

    def test_the_pin_is_a_full_sha256(self):
        self.assertRegex(getattr(self.script, self.HASH_NAME), r"^[0-9a-f]{64}$")


class TessdataTest(_Download, unittest.TestCase):
    SCRIPT = "fetch_tessdata"
    HASH_NAME = "SHA256"

    def download(self):
        return b"traineddata"

    def installed(self):
        return self.dest.exists()

    def test_it_names_a_release_not_a_branch(self):
        self.assertRegex(self.script.URL, r"/tessdata_fast/raw/\d+\.\d+\.\d+/eng\.traineddata$")


class VadModelTest(_Download, unittest.TestCase):
    SCRIPT = "fetch_vad_model"
    HASH_NAME = "WHEEL_SHA256"

    def download(self):
        return _zip({self.script.MODEL_PATH_IN_WHEEL: b"onnx graph"})

    def installed(self):
        return self.dest.exists()

    def test_it_names_one_wheel_not_the_latest_release(self):
        self.assertRegex(self.script.WHEEL_URL, r"/silero_vad-\d+\.\d+\.\d+-py3-none-any\.whl$")
        self.assertNotIn("pypi.org/pypi/", (SCRIPTS / "fetch_vad_model.py").read_text(encoding="utf-8"))


class VoskModelTest(_Download, unittest.TestCase):
    SCRIPT = "fetch_vosk_model"
    HASH_NAME = "MODEL_SHA256"
    ACOUSTIC_MODEL = b"pretend acoustic model"

    def setUp(self):
        self.script = _load(self.SCRIPT)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assets = Path(tmp.name) / "assets"
        self._patch(mock.patch.object(self.script, "ASSETS", self.assets))
        self._patch(mock.patch("builtins.print"))
        # Pin both presets' identity checks to the stand-in archive's acoustic
        # model, the way the real ones are pinned to lgraph's and small's.
        identity = self.script.model_identity
        pinned = {"identity_size": len(self.ACOUSTIC_MODEL),
                  "identity_sha256": hashlib.sha256(self.ACOUSTIC_MODEL).hexdigest()}
        for name in ("LGRAPH", "SMALL"):
            self._patch(mock.patch.object(identity, name, dataclasses.replace(getattr(identity, name), **pinned)))
        self.dest = self.script.destination("lgraph")

    def download(self):
        files = {f"vosk-model-test/{part}/file": b"x" for part in self.script.model_identity.MODEL_PARTS}
        files["vosk-model-test/am/final.mdl"] = self.ACOUSTIC_MODEL
        return _zip(files)

    def installed(self):
        return self.script.is_installed(self.dest)

    def _install_from(self, data: bytes) -> Path:
        archive = self.dest.parent / "model.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(data)
        with mock.patch.object(self.script, self.HASH_NAME, hashlib.sha256(data).hexdigest()):
            self.script.fetch(archive=archive)
        return archive

    def test_it_names_one_versioned_archive(self):
        self.assertRegex(self.script.MODEL_URL, r"/vosk-model-[\w.-]+-\d+\.\d+[\w.-]*\.zip$")

    def test_it_installs_from_an_archive_already_on_disk_without_the_network(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            self._install_from(self.download())
        self.assertTrue(self.installed())

    def test_another_model_in_the_folder_is_replaced_not_kept(self):
        # Regression: the small model stayed in place because any folder
        # with am/conf/graph counted as installed.
        for part in ("am", "conf", "graph", "ivector"):
            (self.dest / part).mkdir(parents=True)
        (self.dest / "README").write_text("US English model for mobile Vosk applications")
        (self.dest / "ivector" / "stale").write_text("old")
        (self.dest / ".gitkeep").touch()
        self.assertFalse(self.installed())

        self._install_from(self.download())

        self.assertTrue(self.installed())
        self.assertFalse((self.dest / "ivector").exists())
        self.assertFalse((self.dest / "README").exists())
        self.assertTrue((self.dest / ".gitkeep").exists())

    def test_the_marker_names_the_model(self):
        self._install_from(self.download())
        marker = self.dest / self.script.model_identity.MARKER_NAME
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), self.script.model_identity.MODEL_NAME)

    def test_the_small_model_goes_in_its_own_folder_and_leaves_the_apps_alone(self):
        self._install_from(self.download())
        data = self.download()
        archive = self.assets / "small.zip"
        archive.write_bytes(data)
        with mock.patch.object(self.script, "SMALL_MODEL_SHA256", hashlib.sha256(data).hexdigest()):
            small = self.script.fetch(archive=archive, model="small")
        identity = self.script.model_identity
        self.assertEqual(small, self.assets / "vosk_model_small")
        self.assertNotEqual(small, self.dest)
        self.assertTrue(self.script.is_installed(small, identity.SMALL))
        self.assertEqual((small / identity.MARKER_NAME).read_text(encoding="utf-8").strip(),
                         "vosk-model-small-en-us-0.15")
        self.assertTrue(self.script.is_installed(self.dest))

    def test_the_small_model_is_checked_against_its_own_pin(self):
        with _serving(self.download()):
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                self.script.fetch(model="small")
        self.assertFalse((self.assets / "vosk_model_small").exists())

    def test_one_presets_model_does_not_pass_as_the_other(self):
        data = self.download()
        archive = self.assets / "small.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(data)
        with mock.patch.object(self.script, "SMALL_MODEL_SHA256", hashlib.sha256(data).hexdigest()):
            small = self.script.fetch(archive=archive, model="small")
        self.assertFalse(self.script.is_installed(small, self.script.model_identity.LGRAPH))

    def test_both_presets_name_one_versioned_archive_and_a_full_sha256(self):
        for name, download in self.script.downloads().items():
            with self.subTest(model=name):
                self.assertRegex(download.url, r"/vosk-model-[\w.-]+-\d+\.\d+[\w.-]*\.zip$")
                self.assertRegex(download.sha256, r"^[0-9a-f]{64}$")

    def test_an_install_that_fails_partway_leaves_the_old_model_as_it_was(self):
        # Review finding: the old model used to be deleted before the new one
        # was in place, so an interrupted install left no model at all.
        (self.dest / "am").mkdir(parents=True)
        (self.dest / "am" / "old").write_text("old model")
        (self.dest / ".gitkeep").touch()
        with mock.patch.object(self.script, "is_installed", return_value=False), \
                self.assertRaises(RuntimeError):
            self._install_from(self.download())
        self.assertEqual((self.dest / "am" / "old").read_text(), "old model")
        leftovers = [p.name for p in self.dest.parent.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])

    def _old_model(self) -> None:
        (self.dest / "am").mkdir(parents=True)
        (self.dest / "am" / "old").write_text("old model")

    def test_an_install_stopped_between_the_two_renames_keeps_the_old_model(self):
        # Ctrl-C after the old model was moved aside and before the new one
        # took its place: the old one is put back, not deleted with the rest.
        self._old_model()
        new = self.script._staging(self.dest, "new")
        real_rename = Path.rename

        def rename(path, target):
            if Path(path) == new:
                raise KeyboardInterrupt
            return real_rename(path, target)

        with mock.patch.object(Path, "rename", rename), self.assertRaises(KeyboardInterrupt):
            self._install_from(self.download())
        self.assertEqual((self.dest / "am" / "old").read_text(), "old model")

    def test_an_old_model_left_aside_by_a_killed_install_is_put_back(self):
        # A hard kill between the renames leaves only `.vosk_model.old`.
        self._old_model()
        self.dest.rename(self.script._staging(self.dest, "old"))
        with mock.patch.object(self.script, "is_installed", return_value=False), \
                self.assertRaises(RuntimeError):
            self._install_from(self.download())
        self.assertEqual((self.dest / "am" / "old").read_text(), "old model")

    def test_the_download_gives_up_on_a_stalled_connection(self):
        self.assets.mkdir(parents=True, exist_ok=True)
        with mock.patch("urllib.request.urlopen", return_value=_Response(b"")) as urlopen:
            self.script._download("https://example.invalid/model.zip", self.assets / "x.zip")
        self.assertGreater(urlopen.call_args.kwargs.get("timeout", 0), 0)

    def test_an_archive_given_when_the_model_is_already_there_is_mentioned(self):
        self._install_from(self.download())
        printed = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            self.script.fetch(archive=self.dest.parent / "model.zip")
        self.assertTrue(any("--force" in line for line in printed), printed)


class EveryScriptTest(unittest.TestCase):
    def test_every_download_script_checks_a_pinned_hash(self):
        for path in sorted(SCRIPTS.glob("fetch_*.py")):
            with self.subTest(script=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertRegex(text, re.compile(r'^[A-Z_]*SHA256 = "[0-9a-f]{64}"$', re.M))
                self.assertIn("hashlib.sha256", text)


if __name__ == "__main__":
    unittest.main()
