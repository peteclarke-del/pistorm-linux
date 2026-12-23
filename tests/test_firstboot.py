"""Running installers on the first boot: finding them, and the runner."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import amigainfo, firstboot, packages  # noqa: E402


def _installer_icon(script: str = "", extra: tuple[str, ...] = ()) -> bytes:
    types = ([f"SCRIPT={script}"] if script else []) + list(extra)
    return amigainfo.new_project_icon("Installer", types)


class Icon(unittest.TestCase):
    def test_project_icon_round_trips(self):
        data = amigainfo.new_project_icon("C:IconX", ["DONOTWAIT"])
        self.assertEqual(amigainfo.read_default_tool(data), "C:IconX")
        self.assertEqual(amigainfo.read_tooltypes(data), ["DONOTWAIT"])


class Finding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def tree(self) -> Path:
        drawer = self.root / "Pkg"
        drawer.mkdir()
        (drawer / "Install_Pkg").write_text("(set x 1)\n")
        (drawer / "Install_Pkg.info").write_bytes(
            _installer_icon(extra=("APPNAME=Pkg", "NOTHING=1")))
        (drawer / "ReadMe").write_text("hi\n")
        (drawer / "ReadMe.info").write_bytes(
            amigainfo.new_project_icon("MultiView"))
        #  An icon whose own file is not there, naming another script.
        (drawer / "Setup.info").write_bytes(_installer_icon("Run_Setup"))
        (drawer / "Run_Setup").write_text("(set y 1)\n")
        return drawer

    def test_finds_installers_by_icon(self):
        drawer = self.tree()
        pair = (str(drawer), packages.STAGING + "/Pkg")
        found = packages.staged_installers({pair: "pkg"})
        self.assertEqual(
            sorted((f.drawer, f.script) for f in found),
            [("Storage/Install/Pkg", "Install_Pkg"),
             ("Storage/Install/Pkg", "Run_Setup")])
        options = {f.script: f.options for f in found}
        self.assertEqual(options["Install_Pkg"], (("APPNAME", "Pkg"),))

    def test_ignores_what_is_not_staged(self):
        drawer = self.tree()
        self.assertEqual(
            packages.staged_installers({(str(drawer), "Programs/Pkg"): "p"}),
            [])

    def test_file_pairs_and_duplicate_icons(self):
        drawer = self.tree()
        stage = packages.STAGING + "/Pkg"
        credit = {(str(drawer / "Install_Pkg.info"), stage): "pkg",
                  (str(drawer / "Install_Pkg"), stage): "pkg"}
        found = packages.staged_installers(credit)
        self.assertEqual([f.script for f in found], ["Install_Pkg"])


class Runner(unittest.TestCase):
    def test_script_runs_each_from_its_drawer_and_cleans_up(self):
        text = firstboot.render([
            firstboot.Job("A", "Storage/Install/A", "Install_A",
                          (("APPNAME", "A"),)),
            firstboot.Job("B", "Storage/Install/B", "Install_B")])
        self.assertIn('CD "SYS:Storage/Install/A"', text)
        self.assertIn('Installer "Install_A" APPNAME "A"', text)
        self.assertLess(text.index("Install_A"), text.index("Install_B"))
        self.assertIn("If NOT EXISTS ENVARC:FirstBoot/2", text)
        self.assertIn("SYS:WBStartup/FirstBoot.info", text)
        self.assertTrue(text.startswith("; Written by the PiStorm imager"))

    def test_famios_goes_last(self):
        jobs = [firstboot.Job("FamiOS", "Storage/Install/FamiOS", "Install"),
                firstboot.Job("A", "Storage/Install/A", "Install_A")]
        order = firstboot.ordered(jobs, last=("Storage/Install/FamiOS",))
        self.assertEqual([j.label for j in order], ["A", "FamiOS"])

    def test_written_into_wbstartup_with_an_icon(self):
        with tempfile.TemporaryDirectory() as tmp:
            pairs = firstboot.write(Path(tmp),
                                    [firstboot.Job("A", "X", "Install")])
            self.assertEqual({d for _s, d in pairs}, {"WBStartup"})
            icon = Path(pairs[1][0]).read_bytes()
            self.assertEqual(amigainfo.read_default_tool(icon), "C:IconX")

    def test_choices(self):
        self.assertTrue(firstboot.runs_installers(firstboot.NOW))
        self.assertTrue(firstboot.runs_installers(firstboot.FIRST_BOOT))
        self.assertFalse(firstboot.runs_installers(firstboot.LEAVE))
        self.assertEqual(firstboot.valid("nonsense"), firstboot.NOW)


if __name__ == "__main__":
    unittest.main()
