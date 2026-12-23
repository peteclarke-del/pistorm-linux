"""The USB stacks and the Bluetooth service that sits on one of them."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
