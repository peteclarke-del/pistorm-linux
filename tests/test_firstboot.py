"""Running installers on the first boot: finding them, and the runner."""
from __future__ import annotations

import dataclasses
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (amigainfo, builder, firstboot,  # noqa: E402
                                 packages)
from pistorm_imager.core.util import Progress                     # noqa: E402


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
            [("Storage/Install/Pkg", "Install_Pkg")])
        options = {f.script: f.options for f in found}
        self.assertEqual(options["Install_Pkg"], (("APPNAME", "Pkg"),))

    def test_an_icon_naming_the_installer_in_system_is_one(self):
        drawer = self.root / "Pkg"
        drawer.mkdir()
        (drawer / "Install").write_text("(set x 1)\n")
        (drawer / "Install.info").write_bytes(amigainfo.new_project_icon(
            "SYS:System/Installer", ["APPNAME=Pkg"]))
        found = packages.staged_installers(
            {(str(drawer), packages.STAGING + "/Pkg"): "pkg"})
        self.assertEqual([f.script for f in found], ["Install"])

    def test_one_installer_to_a_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            drawer = Path(tmp)
            for name, extra in (("Backup_Roadshow_Config", ()),
                                ("Install_Roadshow", ("LANGUAGE=deutsch",
                                                      "APPNAME=Roadshow")),
                                ("Uninstall_Roadshow", ())):
                (drawer / name).write_text("(set y 1)\n")
                (drawer / f"{name}.info").write_bytes(
                    _installer_icon(extra=extra))
            pair = (str(drawer), packages.STAGING + "/Roadshow")
            found = packages.staged_installers({pair: "roadshow"})
            self.assertEqual([f.script for f in found], ["Install_Roadshow"])
            self.assertEqual(found[0].options, (("APPNAME", "Roadshow"),))

    def test_nothing_queued_when_all_remove_or_back_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            drawer = Path(tmp)
            for name in ("Backup_Config", "Uninstall_Pkg"):
                (drawer / name).write_text("(set y 1)\n")
                (drawer / f"{name}.info").write_bytes(_installer_icon())
            pair = (str(drawer), packages.STAGING + "/Pkg")
            self.assertEqual(packages.staged_installers({pair: "pkg"}), [])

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

    def test_failures_do_not_stop_the_script(self):
        text = firstboot.render([firstboot.Job("A", "X", "Install_A")])
        self.assertLess(text.index("FailAt 21"), text.index("Installer \""))
        self.assertNotIn("If ERROR", text)

    def test_missing_installer_says_so_once_and_removes_the_runner(self):
        text = firstboot.render([firstboot.Job("A", "X", "Install_A")])
        missing = text.split("If WARN")[1].split("Else")[0]
        self.assertIn("RequestChoice", missing)
        self.assertNotIn("Set left 1", missing)
        #  Nothing is left set, so the clean-up that follows deletes the
        #  runner, its icon and its state.
        self.assertIn("If $left EQ 0", text.split("Else")[-1])
        self.assertIn("Delete >NIL: SYS:WBStartup/FirstBoot", text)

    def test_icon_carries_a_stack(self):
        with tempfile.TemporaryDirectory() as tmp:
            pairs = firstboot.write(Path(tmp),
                                    [firstboot.Job("A", "X", "Install")])
            icon = Path(pairs[1][0]).read_bytes()
            import struct
            self.assertEqual(struct.unpack_from(">I", icon, 74)[0],
                             firstboot.STACK)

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


class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        drawer = Path(self.tmp.name) / "Pkg"
        drawer.mkdir()
        (drawer / "Install_Pkg").write_text("(set x 1)\n")
        (drawer / "Install_Pkg.info").write_bytes(_installer_icon())
        self.credit = {(str(drawer), packages.STAGING + "/Pkg"): "mcp"}

    def runner(self, **fields):
        fields.setdefault("package_keys", [packages.INSTALLER_KEY])
        config = dataclasses.replace(builder.BuildConfig(), **fields)
        return builder._first_boot_runner(config, self.credit, {}, Progress())

    def test_default_runs_staged_installers_on_first_boot(self):
        self.assertEqual(builder.BuildConfig().installers, firstboot.NOW)
        self.assertTrue(self.runner())

    def test_no_installer_on_the_card_drops_the_runner(self):
        self.assertEqual(self.runner(package_keys=[]), [])

    def test_leave_adds_nothing(self):
        self.assertEqual(self.runner(installers=firstboot.LEAVE), [])

    def test_famios_runs_only_when_asked_for_the_first_boot(self):
        staged = "Storage/Install/FamiOS"
        for choice, expected in ((firstboot.NOW, False),
                                 (firstboot.FIRST_BOOT, True)):
            pairs = self.runner(installers=choice, famios_staged=staged)
            text = Path(pairs[0][0]).read_text()
            self.assertEqual("Storage/Install/FamiOS" in text, expected)
            if expected:
                self.assertGreater(text.index("FamiOS"), text.index("Pkg"))

    def test_a_package_run_by_hand_is_not_queued(self):
        self.assertTrue(packages.CATALOGUE_BY_KEY["picasso96"].run_by_hand)
        drawer = Path(self.tmp.name) / "Picasso96"
        drawer.mkdir()
        (drawer / "InstallPicasso96").write_text("(set x 1)\n")
        (drawer / "InstallPicasso96.info").write_bytes(_installer_icon())
        self.credit[(str(drawer), packages.STAGING + "/Picasso96")] = \
            "picasso96"
        text = Path(self.runner()[0][0]).read_text()
        self.assertIn("Pkg", text)
        self.assertNotIn("Picasso96", text)

    def test_nothing_staged_adds_nothing(self):
        config = builder.BuildConfig()
        self.assertEqual(
            builder._first_boot_runner(config, {}, {}, Progress()), [])

    def test_bad_choice_is_a_problem(self):
        config = dataclasses.replace(builder.BuildConfig(), installers="x")
        self.assertTrue(any("when installers run" in p
                            for p in config.validate()))


if __name__ == "__main__":
    unittest.main()
