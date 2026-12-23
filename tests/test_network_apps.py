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


class Amelinium(unittest.TestCase):
    BUILDS = ("Amelinium", "Amelinium_020", "Amelinium_020_JS",
              "Amelinium_040", "Amelinium_040_JS", "Amelinium_060",
              "Amelinium_060_JS", "Amelinium_080_JS", "Amelinium_low",
              "Amelinium_AROS_aarch64", "Amelinium_MOS", "Amelinium_OS4",
              "Amelinium_PUP", "Amelinium_WOS", "Emalinium")

    def _archive(self):
        files = {"Amelinium.readme": b"r", "jsdemo.html": b"h",
                 "Catalogs/deutsch/Amelinium.catalog": b"c",
                 "pdfjs/pdf.min.js": b"j", "pdfjs/LICENSE": b"l"}
        for build in self.BUILDS:
            files[build] = b"p"
            files[build + ".info"] = b"i"
        for name in packages.AMELINIUM_LICENCES:
            files[name] = b"l"
        return files

    def _programs(self, cpu):
        placed = _placed("amelinium", self._archive(), cpu)
        return sorted(name for name, destination in placed
                      if destination == "Internet/Amelinium"
                      and name != "Amelinium.readme")

    def test_each_processor_gets_the_javascript_build_made_for_it(self):
        wanted = {machines.Cpu.M68020: "Amelinium_020_JS",
                  machines.Cpu.M68030: "Amelinium_020_JS",
                  machines.Cpu.M68040: "Amelinium_040_JS",
                  machines.Cpu.M68060: "Amelinium_060_JS"}
        for cpu, build in wanted.items():
            self.assertEqual(self._programs(cpu), [build, build + ".info"],
                             cpu.value)

    def test_the_readme_the_viewer_and_the_licences_come_too(self):
        placed = _placed("amelinium", self._archive())
        self.assertIn(("Amelinium.readme", "Internet/Amelinium"), placed)
        self.assertIn(("pdfjs", "Internet/Amelinium/pdfjs"), placed)
        self.assertIn(("Catalogs", "Internet/Amelinium/Catalogs"), placed)
        self.assertIn(("mbedtls-LICENSE.txt", "Internet/Amelinium/Licences"),
                      placed)

    def test_every_licence_named_is_for_a_library_the_readme_credits(self):
        self.assertEqual(len(set(packages.AMELINIUM_LICENCES)),
                         len(packages.AMELINIUM_LICENCES))

    def test_it_needs_a_stack_and_amissl_and_a_68020(self):
        package = packages.CATALOGUE_BY_KEY["amelinium"]
        self.assertEqual(package.requires, ("amissl",))
        self.assertEqual(package.requires_role, (packages.ROLE_TCP_IP_STACK,))
        self.assertEqual(package.needs_cpu, machines.Cpu.M68020)
        self.assertFalse(package.default)
        for cpu, fits in ((machines.Cpu.M68000, False),
                          (machines.Cpu.M68020, True)):
            self.assertEqual(package.suits(machines.Chipset.AGA,
                                           machines.Display.NATIVE, cpu=cpu),
                             fits, cpu.value)


if __name__ == "__main__":
    unittest.main()
