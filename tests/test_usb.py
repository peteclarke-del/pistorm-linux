"""The USB stacks and the Bluetooth service that sits on one of them."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import machines, packages          # noqa: E402

#  What the Neptune 6.5 archives hold below their top drawer (the classes are
#  abbreviated to the two this catalogue cares about), checked against the
#  published archives.
NEPTUNE_LAYOUT = {
    "C/USBAddClasses", "C/USBAddHardware", "C/USBErrorlog", "C/USBList",
    "C/USBStart", "DEVS/DataTypes/Neptune", "DEVS/USBClasses/hid.usbclass",
    "DEVS/USBClasses/bthci.usbclass", "Icons/def_Neptune.info", "Install",
    "Install.info", "LIBS/neptune.library", "LIBS/VHI/neptune.vhi",
    "Prefs/NeptuneUSB", "Prefs/NeptuneUSB.info",
    "Prefs/Presets/Neptune/Connect.iff", "WBStartup/USBEject",
    "WBStartup/USBEject.info",
}


#  And the Harald 0.1 archives, less the SDK.
HARALD_LAYOUT = {
    "C/Harald", "DEVS/AHI/harald.audio", "DEVS/AudioModes/HARALD",
    "DEVS/Harald/Services/HaraldAgent", "DEVS/Harald/Services/HaraldAudio",
    "DEVS/Harald/Services/HaraldHID",
    "DEVS/Harald/Transports/btuart.device", "Firmware/BCM4345C0.hcd",
    "Firmware/BCM4345C5.hcd", "Firmware/LICENCE.cypress",
    "Firmware/rtl8761bu_fw.bin", "Firmware/rtl8761bu_config.bin",
    "Harald.readme", "Install-Harald", "Install-Harald.info",
    "LIBS/harald.library", "LICENSE", "Prefs/Harald", "Prefs/Harald.info",
    "RELEASE-NOTES.md",
}


def _present(layout: set[str], inside: str) -> bool:
    return inside in layout or any(name.startswith(inside + "/")
                                   for name in layout)


class Neptune(unittest.TestCase):
    def setUp(self):
        self.neptune = packages.CATALOGUE_BY_KEY["neptune"]

    def test_one_archive_for_each_processor(self):
        urls = dict(self.neptune.download.per_cpu)
        for cpu in (machines.Cpu.M68020, machines.Cpu.M68040,
                    machines.Cpu.M68060):
            self.assertIn(f"Neptune-6.5-{cpu.value[-3:]}.lha",
                          urls[cpu.value], cpu)
            self.assertTrue(urls[cpu.value].startswith(
                "https://github.com/rondoval/neptune-usb-stack/"))

    def test_everything_it_places_is_in_the_archive(self):
        for inside, _destination in self.neptune.download.items:
            self.assertTrue(_present(NEPTUNE_LAYOUT, inside), inside)

    def test_it_asks_what_poseidon_asks(self):
        poseidon = packages.CATALOGUE_BY_KEY["poseidon"]
        for field in ("requires", "pi_models", "min_emu68", "needs_cpu",
                      "default", "category"):
            self.assertEqual(getattr(self.neptune, field),
                             getattr(poseidon, field), field)

    def test_it_starts_with_one_command(self):
        self.assertEqual(self.neptune.startup,
                         ("C:USBStart >NIL: xhci.device {usb_unit}",))
        self.assertEqual(packages.complete_startup(
            self.neptune, [], {packages.USB_UNIT: "1"}),
            ["C:USBStart >NIL: xhci.device 1"])
        self.assertFalse(self.neptune.default)

    def test_it_keeps_the_host_controller_driver(self):
        self.assertIn("xhcidriver", packages.expand(["neptune"]))


class OnlyOneUsbStack(unittest.TestCase):
    def test_both_are_usb_stacks_and_exclusive(self):
        for key in ("poseidon", "neptune"):
            self.assertEqual(packages.CATALOGUE_BY_KEY[key].role,
                             packages.ROLE_USB_STACK)
        self.assertIn(packages.ROLE_USB_STACK, packages.EXCLUSIVE_ROLES)

    def test_expand_keeps_the_first_named(self):
        self.assertNotIn("neptune", packages.expand(["poseidon", "neptune"]))
        self.assertNotIn("poseidon", packages.expand(["neptune", "poseidon"]))
        self.assertIn("poseidon", packages.expand(["poseidon", "neptune"]))

    def test_a_saved_choice_of_poseidon_stays_poseidon(self):
        self.assertEqual(packages.settle_alternatives(["mui", "poseidon"]),
                         ["mui", "poseidon"])

    def test_the_builder_says_which_one_is_installed(self):
        from pistorm_imager.core import builder              # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x", machine_key="a500",
                                     pi_model="pi4",
                                     package_keys=["neptune", "poseidon"])
        said = " ".join(config.concerns())
        self.assertIn("cannot share a card; only USB stack (Neptune) is "
                      "installed", said)
        self.assertNotIn("will carry two", said)

    def test_the_others_are_untouched(self):
        keys = ["mui", "newicons", "deficons", "neptune"]
        self.assertEqual(packages.settle_alternatives(keys), keys)


class Harald(unittest.TestCase):
    def setUp(self):
        self.harald = packages.CATALOGUE_BY_KEY["harald"]

    def fetched(self, pi, chosen=("harald",)):
        """What the build would place, from an archive laid out as the
        published ones are."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "unpacked"
            for name in HARALD_LAYOUT:
                path = root / "Harald" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            with mock.patch.object(packages, "download_archive",
                                   return_value=Path(tmp) / "a.lha"), \
                    mock.patch.object(packages, "unpack", return_value=root):
                pairs = packages.fetch(
                    self.harald, packages.Progress(), machines.Cpu.M68040,
                    list(chosen), pi=pi)
            return sorted((Path(source).relative_to(root / "Harald")
                           .as_posix(), destination)
                          for source, destination in pairs
                          if Path(source).is_relative_to(root))

    def test_one_archive_for_each_processor_named_with_its_date(self):
        urls = dict(self.harald.download.per_cpu)
        for cpu in (machines.Cpu.M68020, machines.Cpu.M68040,
                    machines.Cpu.M68060):
            self.assertTrue(urls[cpu.value].endswith(
                f"Harald-0.1-{cpu.value[-3:]}-20261216.lha"), cpu)

    def test_everything_it_places_is_in_the_archive(self):
        download = self.harald.download
        for inside in ([item[0] for item in download.items]
                       + [item[0] for item in download.pi_items]
                       + [item[0] for item in download.with_items]):
            self.assertTrue(_present(HARALD_LAYOUT, inside), inside)

    def test_the_built_in_chip_driver_goes_only_on_a_pi_4_or_cm4(self):
        for pi in (machines.Pi.PI4, machines.Pi.CM4):
            self.assertIn(("DEVS/Harald/Transports/btuart.device",
                           "Devs/Harald/Transports"), self.fetched(pi))
        for pi in (machines.Pi.PI3, None):
            self.assertFalse([p for p in self.fetched(pi)
                              if "btuart" in p[0]], pi)

    def test_the_firmware_goes_with_its_licences_and_the_sdk_stays_out(self):
        placed = self.fetched(machines.Pi.CM4)
        self.assertIn(("Firmware", "Devs/Firmware"), placed)
        self.assertFalse([p for p in placed if "SDK" in p[0]])

    def test_the_sound_driver_needs_ahi_on_the_card(self):
        audio = [p for p in self.fetched(machines.Pi.CM4)
                 if "AHI" in p[0] or "AudioModes" in p[0]]
        self.assertEqual(audio, [])
        audio = [p for p in self.fetched(machines.Pi.CM4, ("harald", "ahi"))
                 if "AHI" in p[0] or "AudioModes" in p[0]]
        self.assertEqual(len(audio), 2)

    def test_what_it_needs_and_where_it_works(self):
        self.assertEqual(self.harald.requires, ("mui",))
        self.assertEqual(self.harald.pi_models,
                         (machines.Pi.PI4, machines.Pi.CM4))
        self.assertEqual(self.harald.min_emu68, (1, 1))
        self.assertEqual(self.harald.needs_cpu, machines.Cpu.M68020)
        self.assertFalse(self.harald.default)
        self.assertTrue(self.harald.os_advice[0].applies((3, 1)))
        self.assertFalse(self.harald.os_advice[0].applies((3, 2)))

    def test_it_follows_neptune_in_every_order_of_asking(self):
        for keys in (["harald", "neptune"], ["neptune", "harald"]):
            order = packages.expand(keys)
            self.assertLess(order.index("neptune"), order.index("harald"))
        self.assertLess(packages.expand(["harald", "neptune"]).index(
            "xhcidriver"), packages.expand(["harald", "neptune"]).index(
            "neptune"))

    def test_its_start_line_comes_after_neptunes(self):
        from pistorm_imager.core import builder              # noqa: PLC0415
        port = machines.usb_ports(machines.Pi.PI4)[0].value
        for keys in (["harald", "neptune"], ["neptune", "harald"]):
            config = builder.BuildConfig(
                target="/tmp/x", machine_key="a500", pi_model="pi4",
                usb_port=port, package_keys=keys)
            lines = builder._package_startup_lines(config, credit={})
            self.assertEqual(
                [line.split()[0] for line in lines
                 if line.startswith(("C:USBStart", "C:Harald"))],
                ["C:USBStart", "C:Harald"], lines)

    def test_it_needs_no_usb_stack_for_the_built_in_chip(self):
        self.assertNotIn("neptune", packages.expand(["harald"]))
        self.assertNotIn("xhcidriver", packages.expand(["harald"]))

    def test_it_is_refused_beside_poseidon_and_allowed_otherwise(self):
        said = packages.refused_pairs(["harald", "poseidon"])
        self.assertEqual(len(said), 1)
        self.assertIn("Neptune", said[0])
        self.assertEqual(packages.refused_pairs(["poseidon", "harald"]), said)
        self.assertEqual(packages.refused_pairs(["harald", "neptune"]), [])
        self.assertEqual(packages.refused_pairs(["harald"]), [])

    def test_a_build_with_both_is_refused_with_the_reason(self):
        from pistorm_imager.core import builder              # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x", machine_key="a500",
                                     pi_model="pi4",
                                     package_keys=["harald", "poseidon"])
        self.assertTrue([p for p in config.validate()
                         if "cannot be installed with" in p])


class TheirOwnInstallers(unittest.TestCase):
    """When installers are not run now, Neptune and Harald are staged whole
    and their own installers do the work, in the order they must run in."""

    def staged(self, key):
        return packages.for_own_installer(packages.CATALOGUE_BY_KEY[key])

    def test_the_archive_is_staged_whole_with_no_startup_lines(self):
        for key in ("neptune", "harald"):
            package = self.staged(key)
            self.assertFalse(package.download.places_files, key)
            self.assertTrue(package.download.stage.startswith(
                packages.STAGING), key)
            self.assertEqual(package.startup, ())
            self.assertTrue(packages.installs_itself(package), key)
            self.assertEqual(package.download.per_cpu,
                             packages.CATALOGUE_BY_KEY[key].download.per_cpu)

    def test_a_package_without_one_is_unchanged(self):
        mui = packages.CATALOGUE_BY_KEY["mui"]
        self.assertIs(packages.for_own_installer(mui), mui)

    def test_installed_now_it_is_not_staged(self):
        for key in ("neptune", "harald"):
            self.assertFalse(packages.installs_itself(
                packages.CATALOGUE_BY_KEY[key]), key)

    def test_no_startup_line_is_written_for_them_on_the_first_boot(self):
        from pistorm_imager.core import builder, firstboot   # noqa: PLC0415
        port = machines.usb_ports(machines.Pi.PI4)[0].value
        for choice, expected in ((firstboot.NOW, 2),
                                 (firstboot.FIRST_BOOT, 0),
                                 (firstboot.LEAVE, 0)):
            config = builder.BuildConfig(
                target="/tmp/x", machine_key="a500", pi_model="pi4",
                usb_port=port, installers=choice,
                package_keys=["neptune", "harald"])
            lines = [line for line in
                     builder._package_startup_lines(config, credit={})
                     if line.startswith(("C:USBStart", "C:Harald"))]
            self.assertEqual(len(lines), expected, (choice, lines))

    def test_their_installers_run_neptune_first(self):
        from pistorm_imager.core import amigainfo            # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            credit = {}
            for key, script in (("neptune", "Install"),
                                ("harald", "Install-Harald")):
                drawer = Path(tmp) / key
                drawer.mkdir()
                (drawer / script).write_text("(set x 1)\n")
                (drawer / (script + ".info")).write_bytes(
                    amigainfo.new_project_icon("SYS:System/Installer",
                                               [f"APPNAME={key}"]))
                credit[(str(drawer), f"{packages.STAGING}/{key.title()}")] \
                    = key
            found = packages.staged_installers(credit)
        self.assertEqual([(f.package, f.script) for f in found],
                         [("neptune", "Install"),
                          ("harald", "Install-Harald")])


class ADamagedMember(unittest.TestCase):
    def test_the_icon_of_a_file_left_out_is_left_out_too(self):
        pkg = packages.CATALOGUE_BY_KEY["poseidon"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "WBStartup").mkdir()
            (root / "WBStartup/USBEject.info").write_bytes(b"icon")
            (root / "Libs").mkdir()
            (root / "Libs/poseidon.library").write_bytes(b"lib")
            with mock.patch.object(packages, "download_archive",
                                   return_value=Path(tmp) / "a.lha"), \
                    mock.patch.object(packages, "unpack", return_value=root):
                pairs = packages.fetch(pkg, mock.Mock(), machines.Cpu.M68060)
        names = {Path(src).name for src, _dest in pairs}
        self.assertIn("poseidon.library", names)
        self.assertNotIn("USBEject.info", names)


if __name__ == "__main__":
    unittest.main()
