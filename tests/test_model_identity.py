"""Tests for the speech model identity check (`features/voice/model_identity.py`).

Regression cover for the small mobile model staying installed, unnoticed,
after the switch to vosk-model-en-us-0.22-lgraph: the old check accepted any
folder with `am/`, `conf/` and `graph/`. Run with:

    python -m unittest discover -s tests
"""
import tempfile
import unittest
from pathlib import Path

import voice_support

from lector.features.voice import model_identity as mi  # noqa: E402


class CheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lector-model-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_an_empty_folder_is_missing(self):
        self.assertEqual(mi.check(self.dir), mi.MISSING)

    def test_the_tracked_gitkeep_alone_is_missing(self):
        (self.dir / ".gitkeep").touch()
        self.assertEqual(mi.check(self.dir), mi.MISSING)

    def test_a_folder_that_does_not_exist_is_missing(self):
        self.assertEqual(mi.check(self.dir / "nope"), mi.MISSING)

    def test_another_vosk_model_is_wrong(self):
        for part in mi.MODEL_PARTS:
            (self.dir / part).mkdir()
        self.assertEqual(mi.check(self.dir), mi.WRONG)

    def test_a_marker_naming_another_model_is_wrong(self):
        voice_support.fake_installed_model(self.dir)
        (self.dir / mi.MARKER_NAME).write_text("vosk-model-small-en-us-0.15")
        self.assertEqual(mi.check(self.dir), mi.WRONG)

    def test_the_right_marker_on_another_acoustic_model_is_wrong(self):
        voice_support.fake_installed_model(self.dir)
        with open(self.dir / mi.IDENTITY_FILE, "wb") as f:
            f.truncate(15962575)  # the small model's final.mdl
        self.assertEqual(mi.check(self.dir), mi.WRONG)

    def test_marker_and_acoustic_model_together_are_installed(self):
        voice_support.fake_installed_model(self.dir)
        self.assertEqual(mi.check(self.dir), mi.INSTALLED)

    def test_the_small_preset_is_checked_against_its_own_marker_and_size(self):
        voice_support.fake_installed_model(self.dir)  # lgraph's marker and size
        self.assertEqual(mi.check(self.dir, mi.SMALL), mi.WRONG)
        (self.dir / mi.MARKER_NAME).write_text(mi.SMALL.name)
        with open(self.dir / mi.IDENTITY_FILE, "wb") as f:
            f.truncate(mi.SMALL.identity_size)
        self.assertEqual(mi.check(self.dir, mi.SMALL), mi.INSTALLED)
        self.assertEqual(mi.check(self.dir), mi.WRONG)  # never the app's model

    def test_the_presets_live_in_different_folders(self):
        self.assertEqual(set(mi.PRESETS), {"lgraph", "small"})
        self.assertNotEqual(mi.LGRAPH.folder, mi.SMALL.folder)
        self.assertEqual(mi.PRESETS["lgraph"], mi.LGRAPH)

    def test_marker_whitespace_is_ignored(self):
        voice_support.fake_installed_model(self.dir)
        (self.dir / mi.MARKER_NAME).write_text(f"{mi.MODEL_NAME}\r\n")
        self.assertEqual(mi.check(self.dir), mi.INSTALLED)


class DescribeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lector-model-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_is_the_readme_first_line(self):
        (self.dir / "README").write_text("US English model for mobile Vosk applications\n\nCopyright")
        self.assertEqual(mi.describe(self.dir), "US English model for mobile Vosk applications")

    def test_unknown_without_a_readme(self):
        self.assertEqual(mi.describe(self.dir), "unknown")


class InstalledModelTests(unittest.TestCase):
    def test_the_working_copy_has_lectors_model_if_it_has_one_at_all(self):
        # A checkout with no model skips; one with an old model fails, since
        # that state is exactly what went unnoticed before.
        found = mi.check(voice_support.MODEL_DIR)
        if found == mi.MISSING:
            self.skipTest(voice_support.SKIP_REASON)
        self.assertEqual(found, mi.INSTALLED)


if __name__ == "__main__":
    unittest.main()
