"""PiStormBoot: what is placed, and how it shares LoadModule with iconlib."""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder, machines, packages    # noqa: E402
from pistorm_imager.core.util import Progress                   # noqa: E402

TOP = "PiStormBoot/"
FILES = {TOP + "PiStormBoot": b"module", TOP + "IsResident": b"a500",
         TOP + "PiStormBoot.guide": b"g", TOP + "PiStormBoot.readme": b"r",
         TOP + "SD-Card/CMDLINE.BK1": b"1", TOP + "SD-Card/CONFIG.BK1": b"2"}
STARTUP = "C:SetPatch QUIET\nC:IPrefs\nC:LoadWB\n"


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
            pairs = packages.fetch(packages.CATALOGUE_BY_KEY["pistormboot"],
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


def _editor(keys):
    return builder._startup_sequence_editor(
        builder.BuildConfig(package_keys=keys), Progress())


def _edited(keys):
    editor = _editor(keys)
    out = editor.offer("S/Startup-Sequence", STARTUP.encode("latin-1"))
    return out.decode("latin-1").splitlines()


class Entry(unittest.TestCase):
    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["pistormboot"]

    def test_off_by_default_and_needs_loadmodule(self):
        self.assertFalse(self.package.default)
        self.assertEqual(self.package.requires, ("loadmodule",))
        self.assertIn("loadmodule", packages.expand(["pistormboot"]))

    def test_module_to_devs_and_the_archive_docs_staged(self):
        placed = _placed()
        stage = packages.STAGING + "/PiStormBoot"
        self.assertEqual(placed[("PiStormBoot", "Devs")], b"module")
        self.assertIn(("PiStormBoot.guide", stage), placed)
        self.assertIn(("PiStormBoot.readme", stage), placed)
        self.assertIn(("CMDLINE.BK1", stage + "/SD-Card"), placed)

    def test_the_classic_a500_loader_is_left_out(self):
        self.assertFalse([k for k in _placed() if k[0] == "IsResident"])

    def test_note_warns_about_the_config_rewrite(self):
        for text in ("config.txt", "cmdline.txt", "Update", "voltage"):
            self.assertIn(text, self.package.note)

    def test_saving_turns_on_a_writable_boot_partition(self):
        self.assertTrue(builder.BuildConfig(
            package_keys=["pistormboot"]).needs_writable_boot())
        self.assertFalse(builder.BuildConfig(
            package_keys=["iconlib"]).needs_writable_boot())


class SharedLoadModule(unittest.TestCase):
    def test_nothing_is_loaded_over_the_32_disc_update(self):
        config = builder.BuildConfig(package_keys=["pistormboot"],
                                     os_cd="/tmp/AmigaOS3.2CD.iso",
                                     os_cd_release="3.2")
        self.assertIsNone(builder._startup_sequence_editor(config,
                                                           Progress()))

    def test_alone_it_is_one_unconditional_command_with_no_auto(self):
        lines = _editor(["pistormboot"]).lines
        self.assertEqual(
            [line for line in lines if "C:LoadModule" in line and
             "EXISTS" not in line],
            ["   C:LoadModule DEVS:PiStormBoot"])
        self.assertNotIn("AUTO", " ".join(lines))

    def test_iconlib_alone_is_unchanged(self):
        lines = _editor(["iconlib"]).lines
        self.assertIn("      C:LoadModule AUTO", lines)
        self.assertNotIn("PiStormBoot", " ".join(lines))

    def test_together_one_command_carries_both(self):
        lines = _editor(["iconlib", "pistormboot"]).lines
        commands = [line.strip() for line in lines
                    if line.strip().startswith("C:LoadModule")]
        self.assertEqual(commands, ["C:LoadModule AUTO DEVS:PiStormBoot",
                                    "C:LoadModule DEVS:PiStormBoot"])
        #  AUTO, for icon.library, only below Kickstart 3.1.4.
        self.assertLess(lines.index("   IF WARN"),
                        lines.index("      C:LoadModule AUTO DEVS:PiStormBoot"))

    def test_it_is_the_first_thing_in_the_file(self):
        for keys in (["pistormboot"], ["iconlib", "pistormboot"]):
            with self.subTest(keys):
                out = _edited(keys)
                self.assertEqual(out[0], "IF EXISTS C:LoadModule")
                self.assertEqual(out[-3:], STARTUP.splitlines())

    def test_iconlib_still_goes_before_iprefs(self):
        out = _edited(["iconlib", "pistormboot"])
        self.assertLess(out.index("      C:LoadModule AUTO DEVS:PiStormBoot"),
                        out.index("C:IPrefs"))

    def test_it_is_only_added_once(self):
        editor = _editor(["pistormboot"])
        once = editor.offer("S/Startup-Sequence", STARTUP.encode("latin-1"))
        twice = editor.offer("S/Startup-Sequence", once)
        self.assertEqual(once, twice)


if __name__ == "__main__":
    unittest.main()
