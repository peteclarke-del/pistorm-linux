"""The network applications: where their archives are placed, and what is
said about the systems they do not suit."""
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import machines, netconf, packages      # noqa: E402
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


class AmiNetXDuo(unittest.TestCase):
    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["aminetxduo"]

    def _archive(self):
        files = {"AmiNetXDuo/ReadMe": b"r",
                 "AmiNetXDuo/Docs/AmiNetXDuo.guide": b"g",
                 "AmiNetXDuo/Docs/AmiNetXDuo.guide.info": b"i",
                 "AmiNetXDuo/Icons/NetPrefs.info": b"p",
                 "AmiNetXDuo/Icons/NetMeter.info": b"m",
                 "AmiNetXDuo/Devs/Internet/protocols": b"p",
                 "AmiNetXDuo/Devs/Networks/anxgenet.device": b"d",
                 "AmiNetXDuo/Install-AmiNetXDuo": b"s",
                 "AmiNetXDuo/Libs/bsdsocket.library": b"plain"}
        for name in ("bsdsocket.library", "usergroup.library",
                     "tls.library"):
            files[f"AmiNetXDuo/Libs/fat/{name}"] = b"fat"
        for name in (*packages.AMINETXDUO_COMMANDS, "UpdateAmiNetXDuo",
                     "NetWireless", "NetWirelessPrefs"):
            files[f"AmiNetXDuo/C/fat/{name}"] = b"c"
            files[f"AmiNetXDuo/C/{name}"] = b"plain"
        return files

    def test_the_fast_build_of_the_libraries_is_placed(self):
        placed = _placed("aminetxduo", self._archive())
        for name in ("bsdsocket.library", "usergroup.library",
                     "tls.library"):
            self.assertIn((name, "Libs"), placed)
        self.assertEqual(len([1 for name, destination in placed
                              if name == "bsdsocket.library"]), 1)

    def test_the_commands_are_placed_without_the_updater_and_wifi_tools(self):
        placed = _placed("aminetxduo", self._archive())
        in_c = {name for name, destination in placed if destination == "C"}
        self.assertEqual(in_c, set(packages.AMINETXDUO_COMMANDS))
        for left in ("UpdateAmiNetXDuo", "NetWireless", "NetWirelessPrefs"):
            self.assertNotIn(left, in_c)

    def test_the_settings_window_and_meter_get_their_icons(self):
        placed = _placed("aminetxduo", self._archive())
        self.assertIn(("NetPrefs", "Prefs"), placed)
        self.assertIn(("NetPrefs.info", "Prefs"), placed)
        self.assertIn(("NetMeter", "Utilities"), placed)
        self.assertIn(("NetMeter.info", "Utilities"), placed)

    def test_its_own_drivers_and_installer_are_left_in_the_archive(self):
        names = [name for name, _d in _placed("aminetxduo", self._archive())]
        self.assertNotIn("anxgenet.device", names)
        self.assertNotIn("Install-AmiNetXDuo", names)

    def test_the_boot_script_brings_up_every_interface_file(self):
        script = next(w for w in self.package.download.write
                      if w.name == "Network-Startup")
        self.assertEqual(script.destination, "S")
        self.assertIn("C:AddNetInterface DEVS:NetInterfaces/~(#?.info) QUIET",
                      script.text)
        self.assertEqual(self.package.startup[:2],
                         ("IF EXISTS S:Network-Startup",
                          "   Execute S:Network-Startup"))

    def test_it_is_the_stack_and_only_one_stack_can_be(self):
        self.assertEqual(self.package.role, packages.ROLE_TCP_IP_STACK)
        self.assertFalse(self.package.default)
        for rival in ("lwip", "roadshow"):
            self.assertTrue(packages.refused_pairs(["aminetxduo", rival]),
                            rival)

    def test_it_says_it_is_untested_with_the_pi_devices(self):
        self.assertIn("Experimental", self.package.note)
        self.assertIn("not been run here", self.package.note)


class PiNetworkFilesForAStackThatNeedsThePath(unittest.TestCase):
    """AmiNetXDuo looks a bare driver name up in Devs: and the Pi's drivers
    are in Devs/Networks, so its interface files name the path."""

    def _files(self, chosen):
        out = {}
        for key in ("genet", "wifipi"):
            for item in packages.CATALOGUE_BY_KEY[key].download.write:
                if item.wanted(chosen):
                    out.setdefault(key, []).append(
                        item.text.format_map(netconf.settings()))
        return out

    def test_a_driver_is_named_by_its_path(self):
        files = self._files(["genet", "wifipi", "aminetxduo"])
        self.assertEqual(len(files["genet"]), 1)
        self.assertEqual(len(files["wifipi"]), 1)
        self.assertIn("DEVICE=DEVS:Networks/genet.device\n", files["genet"][0])
        self.assertIn("DEVICE=DEVS:Networks/wifipi.device\n",
                      files["wifipi"][0])
        for text in (files["genet"][0], files["wifipi"][0]):
            self.assertIn("CONFIGURE=DHCP\n", text)

    def test_the_cable_wins_the_default_route(self):
        genet = self._files(["genet", "aminetxduo"])["genet"][0]
        self.assertIn("PRIORITY=10\n", genet)

    def test_the_other_stacks_get_the_files_they_had(self):
        for stack, text in (("roadshow", "device=genet.device\n"),
                            ("lwip", "DEVICE=genet.device\n")):
            files = self._files(["genet", stack])["genet"]
            self.assertEqual(len(files), 1, stack)
            self.assertIn(text, files[0], stack)

    def test_not_with_leaves_a_file_out_when_any_named_is_chosen(self):
        item = packages.Written("x", "d", "t", not_with=("a", "b"))
        self.assertTrue(item.wanted([]))
        self.assertTrue(item.wanted(["c"]))
        self.assertFalse(item.wanted(["a"]))
        self.assertFalse(item.wanted(["b", "c"]))


if __name__ == "__main__":
    unittest.main()
