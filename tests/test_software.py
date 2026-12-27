"""Changing the software on a card that is already built."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pistorm_imager.core import amigafs, builder, installed, packages  # noqa: E402
from pistorm_imager.core.util import Progress  # noqa: E402

QUIET = Progress()
BLOCKS = 8000


class Card(unittest.TestCase):
    """A small FFS volume in a temp file, built the way a build builds one."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="pistorm-sw-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.image = self.folder / "vol.img"
        with open(self.image, "w+b") as handle:
            handle.truncate(BLOCKS * amigafs.BLOCK)
        self.handle = open(self.image, "r+b")
        self.addCleanup(self.handle.close)

    def source(self, name: str, files: dict[str, bytes]) -> str:
        top = self.folder / "src" / name
        for relative, data in files.items():
            path = top / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return str(top)

    def fresh(self, pairs, credit, keys=("fblit",)):
        """Format, install the overlays, write the record; return config."""
        config = builder.BuildConfig(target=str(self.image),
                                     package_keys=list(keys))
        volume = amigafs.VolumeWriter.format(self.handle, 0, BLOCKS, "Test")
        spec = builder.AmigaPartitionSpec(overlays=list(pairs))
        landings = builder.Landings()
        builder._apply_overlays(volume, spec, None, QUIET, landings)
        builder._write_manifest_now(volume, config, pairs, credit, QUIET,
                                    landings)
        volume.close()
        return config

    def reader(self):
        return amigafs.Volume(self.handle, 0, BLOCKS)


class ManifestV2(Card):
    def test_the_record_round_trips(self):
        src = self.source("pw", {"PW": b"program", "Docs/PW.guide": b"guide"})
        pair = (src, "Programs/PW")
        self.fresh([pair], {pair: "fblit"})
        found = installed.read(self.reader())
        self.assertFalse(found.legacy)
        package = found.packages["fblit"]
        self.assertEqual(package.label, packages.CATALOGUE_BY_KEY["fblit"].label)
        self.assertEqual(package.dirs, ["Programs/PW"])
        self.assertEqual(package.files["Programs/PW/PW"],
                         installed.digest(b"program"))
        self.assertEqual(package.files["Programs/PW/Docs/PW.guide"],
                         installed.digest(b"guide"))
        self.assertIn("C:FBlit >NIL:", package.startup)

    def test_the_readable_half_is_still_there(self):
        src = self.source("pw", {"PW": b"program"})
        pair = (src, "Programs/PW")
        self.fresh([pair], {pair: "fblit"})
        vol = self.reader()
        text = vol.read_file(vol.find(installed.MANIFEST_PATH)).decode("latin-1")
        self.assertIn("Delete SYS:", text)
        self.assertTrue(all(line.startswith(";") or "/" in line or line == ""
                            or "." in line for line in text.splitlines()))

    def test_a_version_1_record_is_legacy(self):
        text = ("; What the PiStorm imager put on this card.\n"
                "; Written 01-Jan-2026 10:00.\n;\n"
                "; Delete SYS:<path>.\n"
                "\n; FBlit\nPrograms/FBlit  ; whole drawer, 2 files\n"
                "\n; These lines were added to the end of S:User-Startup,\n"
                ";     C:FBlit >NIL:\n")
        found = installed.parse(text)
        self.assertTrue(found.legacy)
        self.assertEqual(found.legacy_labels, ["FBlit"])
        self.assertEqual(found.packages, {})

    def test_no_record_is_not_legacy(self):
        amigafs.VolumeWriter.format(self.handle, 0, BLOCKS, "Test").close()
        found = installed.read(self.reader())
        self.assertFalse(found.present)
        self.assertFalse(found.legacy)


class StartupBlocks(unittest.TestCase):
    def test_each_package_sits_between_its_own_markers(self):
        lines = builder._marked_lines([("a", ["one", "two"]), ("", ["x"]),
                                       ("b", [])])
        self.assertEqual(lines, [";BEGIN pistorm:a", "one", "two",
                                 ";END pistorm:a", "x"])


if __name__ == "__main__":
    unittest.main()
