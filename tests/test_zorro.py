"""Zorro: what is placed, what is written, and where it is offered."""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import amigainfo, machines, packages    # noqa: E402
from pistorm_imager.core.util import Progress           # noqa: E402

TOP = "Zorro-1.71/"
PROGRAMS = ("Zorro", "ZorroUpdate", "ZorroMeter", "ZorroNet", "ZorroTheme")


def _archive():
    files = {TOP + "Zorro.sftp": b"s", TOP + "Zorro.smb": b"m",
             TOP + "Zorro.guide": b"g", TOP + "Zorro.guide.info": b"i",
             TOP + "Themes/Adwaita/folder.info": b"t",
             TOP + "Themes/Adwaita.license": b"l",
             TOP + "Licences/libsmb2.txt": b"l",
             TOP + "C/zopen": b"c", TOP + "C/zsel": b"c",
             TOP + "Install-Zorro": b"script",
             TOP + "Zorro-Startup.info":
                 amigainfo.new_project_icon("C:IconX", ["WINDOW=NIL:"])}
    for name in PROGRAMS:
        files[TOP + name] = b"p"
        files[TOP + name + ".info"] = b"i"
    return files


def _placed(choices=None):
    """(name, destination) -> bytes for what ``fetch`` places; nothing is
    downloaded."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "unpacked"
        for name, data in _archive().items():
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
            pairs = packages.fetch(packages.CATALOGUE_BY_KEY["zorro"],
                                   Progress(), machines.Cpu.M68040,
                                   choices=choices)
        out = {}
        for source, destination in pairs:
            path = Path(source)
            if path.is_dir():
                for file in path.rglob("*"):
                    if file.is_file():
                        rel = file.relative_to(path).as_posix()
                        out[(rel, destination)] = file.read_bytes()
            else:
                out[(path.name, destination)] = path.read_bytes()
        return out


class Entry(unittest.TestCase):
    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["zorro"]

    def test_optional_and_off_by_default(self):
        self.assertFalse(self.package.default)
        self.assertFalse(self.package.essential)

    def test_pinned_to_the_authors_release(self):
        url = self.package.download.url
        self.assertTrue(url.startswith(
            "https://github.com/DeltaSoft-Amiga/Zorro/releases/download/"
            "v1.71/"))
        self.assertTrue(url.endswith("Zorro-1.71-small.lha"))
        self.assertEqual(self.package.staged.url, url)

    def test_the_note_says_where_it_comes_from(self):
        self.assertIn("no licence is stated", self.package.note)
        self.assertIn("author", self.package.note)
        self.assertIn("emulation", self.package.note)

    def test_nothing_it_can_use_is_required(self):
        self.assertEqual(self.package.requires, ())
        self.assertEqual(self.package.requires_role, ())
        for word in ("TCP/IP", "AmiSSL", "XAD", "LhA"):
            self.assertIn(word, self.package.note)


class Gating(unittest.TestCase):
    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["zorro"]

    def test_needs_a_68020(self):
        a1200 = machines.Chipset.AGA
        screen = machines.Display.NATIVE
        self.assertFalse(self.package.suits(a1200, screen,
                                            cpu=machines.Cpu.M68000))
        self.assertFalse(self.package.suits(a1200, screen,
                                            cpu=machines.Cpu.M68010))
        self.assertTrue(self.package.suits(a1200, screen,
                                           cpu=machines.Cpu.M68020))
        self.assertTrue(self.package.suits(a1200, screen,
                                           cpu=machines.Cpu.M68060))

    def test_advised_against_except_on_3_2(self):
        for release in ((3, 0), (3, 1), (3, 1, 4), (3, 5), (3, 9)):
            self.assertTrue(self.package.os_reasons(release), release)
        for release in ((3, 2), (3, 2, 1), (3, 2, 3)):
            self.assertFalse(self.package.os_reasons(release), release)

    def test_clash_with_the_other_desktop_is_advice_only(self):
        clash, = self.package.clashes
        self.assertEqual(clash.other, "dopus5")
        self.assertFalse(clash.refused)
        self.assertTrue(clash.source)
        self.assertTrue(self.package.clash_reasons(["dopus5"]))
        self.assertFalse(self.package.clash_reasons(["scalos"]))


class Placed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.placed = _placed()

    def test_programs_and_icons_go_to_utilities_without_a_drawer(self):
        for name in PROGRAMS:
            self.assertIn((name, "Utilities"), self.placed)
            self.assertIn((name + ".info", "Utilities"), self.placed)
        for name in ("Zorro.sftp", "Zorro.smb", "Zorro.guide",
                     "Zorro.guide.info"):
            self.assertIn((name, "Utilities"), self.placed)

    def test_themes_beside_the_program_and_commands_in_c(self):
        self.assertIn(("Adwaita/folder.info", "Utilities/Themes"),
                      self.placed)
        self.assertIn(("zopen", "C"), self.placed)
        self.assertIn(("zsel", "C"), self.placed)

    def test_the_installer_script_is_not_copied_in(self):
        self.assertNotIn(("Install-Zorro", "Utilities"), self.placed)

    def test_the_start_script_runs_the_desktop_and_waits_for_its_port(self):
        text = self.placed[("Zorro", "WBStartup")].decode("latin-1")
        lines = [line for line in text.splitlines()
                 if not line.startswith(";")]
        self.assertEqual(lines, [
            'Run >NIL: "SYS:Utilities/Zorro" DESKTOP',
            "SYS:Rexxc/WaitForPort ZORRO.DESKTOP"])

    def test_the_start_icon_carries_the_installers_tool_types(self):
        icon = self.placed[("Zorro.info", "WBStartup")]
        entries = amigainfo.read_tooltypes(icon)
        for entry in ("STARTPRI=100", "DELAY=1", "WINDOW=NIL:"):
            self.assertIn(entry, entries)

    def test_the_icon_theme_is_the_amiga_icons(self):
        prefs = self.placed[("Zorro.prefs", "Prefs/Env-Archive/Zorro")]
        self.assertEqual(prefs.decode(), "# Zorro settings\nIconTheme=\n")


def _script(placed, name):
    text = placed[(name, "WBStartup")].decode("latin-1")
    return [line for line in text.splitlines() if not line.startswith(";")]


class StartModes(unittest.TestCase):
    """The three answers Install-Zorro offers, and the meter question."""

    def test_the_window_starts_without_the_desktop_or_the_wait(self):
        placed = _placed({"start": "window"})
        self.assertEqual(_script(placed, "Zorro"),
                         ['Run >NIL: "SYS:Utilities/Zorro"'])
        entries = amigainfo.read_tooltypes(placed[("Zorro.info", "WBStartup")])
        for entry in ("STARTPRI=100", "DELAY=1", "WINDOW=NIL:"):
            self.assertIn(entry, entries)

    def test_not_started_writes_no_script_and_no_icon(self):
        placed = _placed({"start": "none"})
        self.assertNotIn(("Zorro", "WBStartup"), placed)
        self.assertNotIn(("Zorro.info", "WBStartup"), placed)
        self.assertIn(("Zorro", "Utilities"), placed)

    def test_the_meter_is_off_unless_asked_for(self):
        placed = _placed()
        self.assertNotIn(("ZorroMeter", "WBStartup"), placed)
        self.assertNotIn(("ZorroMeter.info", "WBStartup"), placed)

    def test_the_meter_script_and_icon(self):
        placed = _placed({"meter": "yes"})
        self.assertEqual(_script(placed, "ZorroMeter"),
                         ['Run >NIL: "SYS:Utilities/ZorroMeter"'])
        entries = amigainfo.read_tooltypes(
            placed[("ZorroMeter.info", "WBStartup")])
        for entry in ("STARTPRI=-99", "DONOTWAIT=", "WINDOW=NIL:"):
            self.assertIn(entry, entries)
        self.assertEqual(_script(placed, "Zorro")[0],
                         'Run >NIL: "SYS:Utilities/Zorro" DESKTOP')

    def test_the_meter_goes_with_any_start_mode(self):
        placed = _placed({"start": "none", "meter": "yes"})
        self.assertIn(("ZorroMeter", "WBStartup"), placed)
        self.assertNotIn(("Zorro", "WBStartup"), placed)

    def test_the_default_is_the_desktop(self):
        self.assertEqual(_placed(), _placed({"start": "desktop"}))


class Staged(unittest.TestCase):
    def test_its_own_installer_is_staged_whole(self):
        own = packages.for_own_installer(packages.CATALOGUE_BY_KEY["zorro"])
        self.assertEqual(own.download.stage, packages.STAGING + "/Zorro")
        self.assertEqual(own.startup, ())


if __name__ == "__main__":
    unittest.main()
