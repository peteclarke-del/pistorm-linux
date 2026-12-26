"""PiStorm3D: what is placed, and where it is offered."""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import machines, packages    # noqa: E402
from pistorm_imager.core.util import Progress          # noqa: E402

TOP = "PiStorm3D/"
FILES = {TOP + "bin/minigl.library": b"lib",
         TOP + "licences/License_MiniGL_Library.txt": b"l1",
         TOP + "licences/License_V3D_ThirdParty.txt": b"l2",
         TOP + "Readme.md": b"r", TOP + "FAQ": b"f",
         TOP + "demos/cube": b"demo", TOP + "SDK/README.txt": b"sdk"}


def _placed():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "unpacked"
        for name, data in FILES.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        cache = Path(tmp) / "cache"
        cache.mkdir()
        with unittest.mock.patch.object(packages, "cache_dir",
                                        lambda: cache), \
                unittest.mock.patch.object(packages, "download_archive",
                                           lambda *a, **k: Path("a.lha")), \
                unittest.mock.patch.object(packages, "unpack",
                                           lambda *a, **k: root):
            pairs = packages.fetch(packages.CATALOGUE_BY_KEY["pistorm3d"],
                                   Progress(), machines.Cpu.M68040)
        out = {}
        for source, destination in pairs:
            path = Path(source)
            if path.is_dir():
                for file in path.rglob("*"):
                    if file.is_file():
                        out[(file.relative_to(path).as_posix(),
                             destination)] = file.read_bytes()
            else:
                out[(path.name, destination)] = path.read_bytes()
        return out


class Entry(unittest.TestCase):
    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["pistorm3d"]

    def test_off_by_default_and_needs_the_rtg_subsystem(self):
        self.assertFalse(self.package.default)
        self.assertFalse(self.package.essential)
        self.assertEqual(self.package.requires, ("picasso96",))
        self.assertTrue(self.package.rtg_only)

    def test_library_goes_to_libs_and_licences_travel_with_it(self):
        placed = _placed()
        self.assertEqual(placed[("minigl.library", "Libs")], b"lib")
        stage = packages.STAGING + "/PiStorm3D"
        self.assertIn(("License_MiniGL_Library.txt", stage + "/licences"),
                      placed)
        self.assertIn(("License_V3D_ThirdParty.txt", stage + "/licences"),
                      placed)
        self.assertIn(("Readme.md", stage), placed)
        self.assertIn(("FAQ", stage), placed)

    def test_demos_and_sdk_are_not_installed(self):
        stage = packages.STAGING + "/PiStorm3D"
        self.assertEqual(set(_placed()), {
            ("minigl.library", "Libs"),
            ("License_MiniGL_Library.txt", stage + "/licences"),
            ("License_V3D_ThirdParty.txt", stage + "/licences"),
            ("Readme.md", stage), ("FAQ", stage)})

    def test_pi4_and_cm4_only(self):
        for model, expected in ((machines.Pi.PI4, True),
                                (machines.Pi.CM4, True),
                                (machines.Pi.PI3, False),
                                (None, False)):
            with self.subTest(model):
                self.assertEqual(
                    self.package.suits(machines.Chipset.AGA,
                                       machines.Display.RTG_HDMI, pi=model,
                                       emu68_tag="v1.1.0-beta.1"),
                    expected)

    def test_note_names_the_limits(self):
        for text in ("minigl.library 29", "BGRA32", "fast_page_zero"):
            self.assertIn(text, self.package.note)


if __name__ == "__main__":
    unittest.main()
