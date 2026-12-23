"""FamiOS: unpacking the installer and reproducing it on a staged tree."""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import amigaos, famios                      # noqa: E402
from pistorm_imager.core.machines import Cpu                         # noqa: E402
from pistorm_imager.core.util import Progress                        # noqa: E402


def _lib(major: int, minor: int, tag: str = "") -> bytes:
    return f"\x00\x00$VER: x.library {major}.{minor} {tag}\x00".encode()


FILES = {
    "Install": "(set #x 1)\n",
    "DISCLAIMER.txt": "As is.\n",
    "Files/FamiOS/Version": "2026-12-22.1439\n",
    "Files/FamiOS/Legal/LICENSE.txt": "Licence text\n",
    "Files/FamiOS/Start": "; start\nEcho hi\n",
    "Files/FamiOS/Notes": "plain words\n",
    "Files/FamiOS/Rescue": ".KEY SYSTEM/K\necho hi\n",
    "Files/FamiOS/FamiDock": "binary",
    "Files/FamiOS/Download.info": "icon",
    "Files/FamiOS/StartMenu.list": "Files|SYS:FamiOS/FamiFiles\n",
    "Files/FamiOS/Pinned.list": "pins\n",
    "Files/FamiOS/Meteo.data": "town\n",
    "Files/FamiOS/NoShadow.off": "",
    "Files/FamiOS/Theme/wall": "wall",
    "Files/FamiOS/Examples/one": "ex",
    "Files/FamiOS.info": "drawer icon",
    "Files/Fonts/FamiSans.font": "font",
    "Files/AmiMate/Programs/mate": "bin",
    "Files/AmiMate/Programs/AmiMate": "bin",
    "Files/AmiMate/Profiles/Assistant.md": "profile",
    "Files/AmiMate/WBStartup/AmiMate.info": "icon",
    "Files/AmiMate/WBStartup/AmiWifi.info": "icon",
    "Files/AmiSSL/Certs/ca.pem": "cert",
    "Files/AmiSSL/Libs/amisslmaster.library": _lib(5, 20),
    "Files/AmiSSL/Libs/AmiSSL/68060/amissl_v362.library": _lib(4, 1, "060"),
    "Files/AmiSSL/Libs/AmiSSL/68020-40/amissl_v362.library": _lib(4, 1, "02040"),
}


def _zip(path: Path, files: dict[str, object] = FILES) -> None:
    with zipfile.ZipFile(path, "w") as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.archive = self.tmp / "famios-install.zip"
        _zip(self.archive)
        self.installer = famios.unpack(self.archive, self.tmp / "unpacked")
        self.system = self.tmp / "sys"
        self.system.mkdir()

    def run_install(self, **kwargs):
        kwargs.setdefault("cpu", Cpu.M68040)
        return famios.install(self.installer, self.system, **kwargs)

    def text(self, relative: str) -> str:
        return (self.system / relative).read_text(encoding="latin-1")


class UnpackTests(Base):
    def test_identifies_the_archive(self):
        self.assertEqual(self.installer.version, "2026-12-22.1439")
        self.assertEqual(len(self.installer.sha256), 64)
        self.assertEqual(self.installer.sha256, famios.sha256_of(self.archive))
        self.assertEqual(famios.licence_text(self.installer.root),
                         "Licence text\n")
        self.assertEqual(famios.disclaimer_text(self.installer.root),
                         "As is.\n")

    def test_changed_layout_is_reported(self):
        bad = {k: v for k, v in FILES.items() if "LICENSE" not in k}
        _zip(self.tmp / "bad.zip", bad)
        with self.assertRaises(famios.FamiosError) as caught:
            famios.unpack(self.tmp / "bad.zip", self.tmp / "bad")
        self.assertIn("LICENSE.txt", str(caught.exception))

    def test_missing_installed_folder_is_reported(self):
        bad = {k: v for k, v in FILES.items() if "Fonts" not in k}
        _zip(self.tmp / "bad.zip", bad)
        with self.assertRaises(famios.FamiosError) as caught:
            famios.unpack(self.tmp / "bad.zip", self.tmp / "bad")
        self.assertIn("Files/Fonts", str(caught.exception))

    def test_unsafe_path_refused(self):
        _zip(self.tmp / "evil.zip", {**FILES, "../escape": "x"})
        with self.assertRaises(famios.FamiosError):
            famios.unpack(self.tmp / "evil.zip", self.tmp / "evil")
        self.assertFalse((self.tmp / "escape").exists())

    def test_not_a_zip(self):
        (self.tmp / "no.zip").write_bytes(b"nope")
        with self.assertRaises(famios.FamiosError):
            famios.unpack(self.tmp / "no.zip", self.tmp / "no")

    def test_wrapping_folder_is_found(self):
        _zip(self.tmp / "w.zip", {f"famios/{k}": v for k, v in FILES.items()})
        found = famios.unpack(self.tmp / "w.zip", self.tmp / "w")
        self.assertEqual(found.root.name, "famios")


class CpuTests(unittest.TestCase):
    def test_offered_from_a_68030_or_on_a_pistorm(self):
        self.assertFalse(famios.supported(Cpu.M68000, False))
        self.assertFalse(famios.supported(Cpu.M68020, False))
        self.assertTrue(famios.supported(Cpu.M68030, False))
        self.assertTrue(famios.supported(Cpu.M68060, False))
        self.assertTrue(famios.supported(Cpu.M68000, True))
        self.assertIn("68020", famios.requirement(Cpu.M68020, False))
        self.assertEqual(famios.requirement(Cpu.M68040, True), "")


class InstallTests(Base):
    def test_files_land_where_the_script_puts_them(self):
        result = self.run_install()
        for relative in ("FamiOS/Start", "FamiOS/FamiDock",
                         "FamiOS/Theme/wall", "FamiOS/Examples/one",
                         "FamiOS/NoShadow.off", "FamiOS/Pinned.list",
                         "FamiOS/Meteo.data", "FamiOS.info",
                         "Fonts/FamiSans.font", "C/mate", "C/AmiMate",
                         "AmiMate/Profiles/Assistant.md",
                         "WBStartup/AmiMate.info", "Home/Desktop"):
            self.assertTrue((self.system / relative).exists(), relative)
        self.assertTrue((self.system / "Home/Downloads.info").is_file())
        self.assertGreater(result.files, 10)

    def test_start_menu_gets_the_missing_programs_once(self):
        self.run_install()
        lines = self.text("FamiOS/StartMenu.list").splitlines()
        self.assertEqual(lines[0], "Files|SYS:FamiOS/FamiFiles")
        self.assertIn("Store|SYS:FamiOS/FamiStore||System", lines)
        self.assertEqual(len(lines), 9)

    def test_backdrop_and_prefs_backup(self):
        prefs = self.system / "Prefs/Env-Archive/Sys"
        prefs.mkdir(parents=True)
        (prefs / "font.prefs").write_bytes(b"FONT")
        self.run_install()
        self.assertEqual(self.text(".backdrop"), ":Home/Downloads\n")
        backup = self.system / "FamiOS/Backup/Prefs"
        self.assertEqual((backup / "font.prefs").read_bytes(), b"FONT")
        self.assertTrue((backup / "palette.prefs.none").exists())
        self.assertFalse((backup / "palette.prefs").exists())

    def test_backdrop_keeps_existing_lines(self):
        (self.system / ".backdrop").write_text("SYS:\n")
        self.run_install()
        self.assertEqual(self.text(".backdrop"), "SYS:\n:Home/Downloads\n")

    def test_user_startup_backup(self):
        self.run_install(user_startup_before=b"; before\n")
        self.assertEqual(self.text("FamiOS/Backup/User-Startup"), "; before\n")

    def test_user_startup_in_the_tree_is_backed_up_not_written(self):
        (self.system / "S").mkdir()
        (self.system / "S/User-Startup").write_text("; mine\n")
        result = self.run_install()
        self.assertEqual(self.text("FamiOS/Backup/User-Startup"), "; mine\n")
        self.assertEqual(self.text("S/User-Startup"), "; mine\n")
        self.assertEqual(result.blocks[0][0], "FamiOS")

    def test_scripts_get_the_script_bit(self):
        self.run_install()
        meta = amigaos.read_sidecar(self.system / "FamiOS/Start")
        self.assertEqual(meta.protect & famios.SCRIPT_BIT, famios.SCRIPT_BIT)
        rescue = amigaos.read_sidecar(self.system / "FamiOS/Rescue")
        self.assertEqual(rescue.protect & famios.SCRIPT_BIT, famios.SCRIPT_BIT)
        self.assertIsNone(amigaos.read_sidecar(self.system / "FamiOS/Notes"))
        self.assertIsNone(amigaos.read_sidecar(self.system / "FamiOS/Version"))

    def test_blocks(self):
        result = self.run_install()
        self.assertEqual([name for name, _ in result.blocks],
                         ["FamiOS", "AmiSSL"])
        self.assertEqual(result.blocks[0][1],
                         ["If Exists SYS:FamiOS/Start",
                          "   Execute SYS:FamiOS/Start", "EndIf"])
        self.assertEqual(result.blocks[1][1],
                         ['Assign AmiSSL: "SYS:AmiSSL"',
                          "Assign LIBS: AmiSSL:Libs ADD"])
        self.assertEqual(famios.format_block(*result.blocks[0])[0],
                         ";BEGIN FamiOS")
        self.assertEqual(famios.format_block(*result.blocks[0])[-1],
                         ";END FamiOS")
        self.assertFalse((self.system / "S/User-Startup").exists())

    def test_amissl_library_follows_the_cpu(self):
        self.run_install()
        lib = self.system / "AmiSSL/Libs/AmiSSL/amissl_v362.library"
        self.assertIn(b"02040", lib.read_bytes())
        self.assertTrue((self.system / "AmiSSL/Certs/ca.pem").exists())

    def test_amissl_060(self):
        self.run_install(cpu=Cpu.M68060)
        lib = self.system / "AmiSSL/Libs/AmiSSL/amissl_v362.library"
        self.assertIn(b"060", lib.read_bytes())

    def test_amissl_only_if_newer_and_no_second_assign(self):
        mine = self.system / "AmiSSL/Libs"
        (mine / "AmiSSL").mkdir(parents=True)
        (mine / "amisslmaster.library").write_bytes(_lib(5, 30, "mine"))
        (mine / "AmiSSL/amissl_v362.library").write_bytes(_lib(4, 0, "old"))
        (self.system / "AmiSSL/Certs").mkdir()
        result = self.run_install(
            amissl_present=True,
            amissl_at=(self.system / "AmiSSL", "SYS:AmiSSL"))
        self.assertEqual([n for n, _ in result.blocks], ["FamiOS"])
        self.assertIn(b"mine", (mine / "amisslmaster.library").read_bytes())
        self.assertIn(b"02040",
                      (mine / "AmiSSL/amissl_v362.library").read_bytes())
        self.assertFalse((self.system / "AmiSSL/Certs/ca.pem").exists())
        self.assertFalse((self.system / "SYS:AmiSSL").exists())

    def test_amissl_6_keeps_its_master_and_both_libraries_are_left(self):
        #  AmiSSL 6 is laid over AmiSSL 5; FamiOS copies only what is newer.
        libs = self.system / "AmiSSL/Libs"
        (libs / "AmiSSL").mkdir(parents=True)
        (libs / "amisslmaster.library").write_bytes(_lib(6, 2, "six"))
        (libs / "AmiSSL/amissl_v41x.library").write_bytes(_lib(6, 2, "six"))
        (self.system / "AmiSSL/Certs").mkdir()
        self.run_install(amissl_present=True,
                         amissl_at=(self.system / "AmiSSL", "SYS:AmiSSL"))
        self.assertIn(b"six", (libs / "amisslmaster.library").read_bytes())
        self.assertIn(b"six",
                      (libs / "AmiSSL/amissl_v41x.library").read_bytes())
        self.assertTrue((libs / "AmiSSL/amissl_v362.library").exists())

    def test_amissl_on_another_volume(self):
        work = self.tmp / "work"
        work.mkdir()
        result = self.run_install(amissl_at=(work, "Work:AmiSSL"))
        self.assertTrue((work / "Libs/amisslmaster.library").exists())
        self.assertFalse((self.system / "AmiSSL").exists())
        blocks = dict(result.blocks)
        self.assertIn('Assign AmiSSL: "Work:AmiSSL"', blocks["AmiSSL"])
        self.assertEqual(result.amissl, "Work:AmiSSL")

    def test_present_assign_needs_a_location(self):
        with self.assertRaises(ValueError):
            self.run_install(amissl_present=True)

    def test_wifi_icon_follows_the_probe(self):
        self.run_install()
        self.assertFalse((self.system / "WBStartup/AmiWifi.info").exists())
        net = self.system / "PiStorm/Network"
        net.mkdir(parents=True)
        (net / "Network.rexx").write_text("")
        (self.system / "Devs/Networks").mkdir(parents=True)
        (self.system / "Devs/Networks/wifipi.device").write_text("")
        self.run_install()
        self.assertTrue((self.system / "WBStartup/AmiWifi.info").exists())

    def test_parts_can_be_left_out(self):
        result = self.run_install(parts=(famios.PART_AMIMATE,))
        self.assertTrue((self.system / "C/mate").exists())
        self.assertFalse((self.system / "FamiOS").exists())
        self.assertEqual(result.blocks, [])

    def test_second_install_keeps_the_users_lists(self):
        self.run_install()
        (self.system / "FamiOS/Pinned.list").write_text("mine\n")
        (self.system / "FamiOS/NoShadow.off").unlink()
        self.run_install()
        self.assertEqual(self.text("FamiOS/Pinned.list"), "mine\n")
        self.assertFalse((self.system / "FamiOS/NoShadow.off").exists())
        self.assertEqual(len(self.text("FamiOS/StartMenu.list").splitlines()),
                         9)


class StageTests(Base):
    def test_installer_staged_whole(self):
        count = famios.stage_installer(self.installer, self.system,
                                       "Storage/Install/FamiOS")
        drawer = self.system / "Storage/Install/FamiOS"
        self.assertEqual(count, len(FILES))
        for name, data in FILES.items():
            self.assertEqual((drawer / name).read_bytes(),
                             data.encode() if isinstance(data, str) else data)


class FetchTests(Base):
    def test_recent_cache_is_used_without_a_request(self):
        from pistorm_imager.core import emu68
        emu68._CACHE = self.tmp / "cache"
        self.addCleanup(setattr, emu68, "_CACHE", None)
        (self.tmp / "cache").mkdir()
        (self.tmp / "cache/packages").mkdir()
        (self.tmp / "cache/packages" / famios.ARCHIVE_NAME).write_bytes(
            self.archive.read_bytes())
        got = famios.fetch(Progress(), url="http://invalid.invalid/x.zip")
        self.assertEqual(got.read_bytes(), self.archive.read_bytes())

    def test_failure_without_a_cache_is_an_error(self):
        from pistorm_imager.core import emu68
        emu68._CACHE = self.tmp / "cache2"
        self.addCleanup(setattr, emu68, "_CACHE", None)
        (self.tmp / "cache2").mkdir()
        with self.assertRaises(famios.FamiosError):
            famios.fetch(Progress(), url="file:///nonexistent/x.zip")


if __name__ == "__main__":
    unittest.main()
