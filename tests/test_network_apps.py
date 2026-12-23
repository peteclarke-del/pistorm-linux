"""The network applications: where their archives are placed, and what is
said about the systems they do not suit."""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import machines, packages      # noqa: E402
from pistorm_imager.core.util import Progress           # noqa: E402


def _placed(key, files, cpu=machines.Cpu.M68040):
    """What ``fetch`` places for ``key``, from an archive holding ``files``
    (path -> bytes); nothing is downloaded."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name) / "unpacked"
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    cache = Path(tmp.name) / "cache"
    cache.mkdir()
    package = packages.CATALOGUE_BY_KEY[key]
    with unittest.mock.patch.object(packages, "cache_dir", lambda: cache), \
            unittest.mock.patch.object(packages, "download_archive",
                                       lambda *a, **k: Path("a.lha")), \
            unittest.mock.patch.object(packages, "unpack",
                                       lambda *a, **k: root):
        pairs = packages.fetch(package, Progress(), cpu)
    out = sorted((Path(source).name, destination)
                 for source, destination in pairs)
    tmp.cleanup()
    return out


class AmiMail(unittest.TestCase):
    ARCHIVE = {
        "AmiMAIL Free/AmiMAIL_EN.guide": b"g",
        "AmiMAIL Free/AmiMAIL_EN.guide.info": b"i",
        "AmiMAIL Free/AmiMAIL_DE.guide": b"g",
        "AmiMAIL Free/AmiMAIL_DE.guide.info": b"i",
        "AmiMAIL Free/Setup/AmiMAIL-Free": b"p",
        "AmiMAIL Free/Setup/AmiMAIL_Classic.info": b"c",
        "AmiMAIL Free/Setup/AmiMAIL_Mason.info": b"m",
        "AmiMAIL Free/Setup/Locale/Catalogs/AmiMAIL.cd": b"cd",
        "AmiMAIL Free/Setup/Locale/Catalogs/deutsch/AmiMAIL.catalog": b"c",
        "AmiMAIL Free/Setup/Locale/Catalogs/deutsch/AmiMAIL.ct": b"t",
        "AmiMAIL Free/Setup/Notifications/newmail-Chime.8svx": b"s",
        "AmiMAIL Free/Install-AmiMAIL": b"script",
    }

    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["amimail"]
        self.placed = _placed("amimail", self.ARCHIVE)

    def test_the_program_runs_under_the_name_its_icon_has(self):
        self.assertIn(("AmiMAIL-Free", "Internet/AmiMAIL"), self.placed)
        self.assertIn(("AmiMAIL-Free.info", "Internet/AmiMAIL"), self.placed)

    def test_the_installer_and_the_other_icon_are_left_behind(self):
        names = [name for name, _d in self.placed]
        for left in ("Install-AmiMAIL", "AmiMAIL_Classic.info",
                     "AmiMAIL_Mason.info", "AmiMAIL.cd", "AmiMAIL.ct"):
            self.assertNotIn(left, names)

    def test_the_guides_and_the_german_catalogue_are_beside_the_program(self):
        self.assertIn(("AmiMAIL_EN.guide", "Internet/AmiMAIL/Guides"),
                      self.placed)
        self.assertIn(("AmiMAIL.catalog",
                       "Internet/AmiMAIL/Catalogs/deutsch"), self.placed)

    def test_the_sounds_go_where_the_installer_puts_them(self):
        self.assertIn(("Notifications", "Prefs/Presets/Notifications"),
                      self.placed)

    def test_it_needs_a_stack_and_amissl_and_a_68020(self):
        self.assertEqual(self.package.requires, ("amissl",))
        self.assertEqual(self.package.requires_role,
                         (packages.ROLE_TCP_IP_STACK,))
        self.assertEqual(self.package.needs_cpu, machines.Cpu.M68020)

    def test_only_3_2_and_3_9_escape_the_advice(self):
        said = {release: bool(self.package.os_reasons(release))
                for release in ((3, 0), (3, 1), (3, 1, 4), (3, 2), (3, 5),
                                (3, 9))}
        self.assertEqual(said, {(3, 0): True, (3, 1): True, (3, 1, 4): True,
                                (3, 2): False, (3, 5): True, (3, 9): False})

    def test_it_is_fetched_and_never_bundled_and_off_by_default(self):
        self.assertFalse(self.package.default)
        self.assertTrue(self.package.download.url.startswith("https://"))
        self.assertIn("never bundled", self.package.note)


if __name__ == "__main__":
    unittest.main()
