"""The emu68 driver stack: every package that takes files from it names
paths that exist in the pinned release."""
import unittest

from pistorm_imager.core import packages

#  The members of emu68-drivers-2.4.2.lha that a package could take. The
#  rangeops build has the same layout.
LAYOUT = frozenset((
    "C",
    "C/AddNetInterface",
    "C/GetNetStatus",
    "C/NetLogViewer",
    "C/NetLogViewer.info",
    "C/NetShutdown",
    "C/NetSpeed",
    "C/NetSpeed.info",
    "C/RemoveNetInterface",
    "C/ShowNetStatus",
    "C/VCHIQInfo",
    "C/arp",
    "C/emu68check",
    "C/genet-stats",
    "C/lspci",
    "C/mdns",
    "C/netdev-stats",
    "C/netinfo",
    "C/nvmeadm",
    "C/nvmeinfo",
    "C/ping",
    "C/traceroute",
    "DEVS",
    "DEVS/AHI",
    "DEVS/AHI/videocore.audio",
    "DEVS/AudioModes",
    "DEVS/AudioModes/VIDEOCORE",
    "DEVS/Networks",
    "DEVS/Networks/genet.device",
    "DEVS/USBHardware",
    "DEVS/USBHardware/xhci-legacy.device",
    "DEVS/USBHardware/xhci.device",
    "DEVS/nvme.device",
    "DEVS/vchiq.device",
    "ENVARC",
    "ENVARC/netstack.prefs.default",
    "LIBS",
    "LIBS/bcmpcie.library",
    "LIBS/bsdsocket.library",
    "LIBS/gic400.library",
    "LIBS/openpci.library",
    "Storage",
    "Storage/NetInterfaces",
    "Storage/NetInterfaces/genet",
))


def _known(path):
    return path in LAYOUT or any(m.startswith(path + "/") for m in LAYOUT)


class DriverStackLayout(unittest.TestCase):
    def stack_packages(self):
        return [p for p in packages.CATALOGUE if p.download
                and p.download.path in packages.DRIVER_STACK_BUILDS.values()]

    def test_both_builds_are_the_same_release(self):
        for flavour, url in packages.DRIVER_STACK_BUILDS.items():
            self.assertIn("/v2.4.2/emu68-drivers-2.4.2", url, flavour)
        self.assertTrue(packages.DRIVER_STACK_RANGEOPS.endswith(
            "-rangeops.lha"))

    def test_the_stack_is_taken_by_the_packages_that_expect_it(self):
        keys = {p.key for p in self.stack_packages()}
        self.assertEqual(keys, {"xhcidriver", "genet", "lwip", "nvme"})

    def test_every_item_exists_in_the_release(self):
        for package in self.stack_packages():
            for inside, _dest in package.download.items:
                with self.subTest(package.key, item=inside):
                    self.assertTrue(_known(inside), inside)
            for inside, _dest, _name in package.download.rename:
                with self.subTest(package.key, rename=inside):
                    self.assertTrue(_known(inside), inside)

    def test_nothing_points_at_a_removed_path(self):
        for package in self.stack_packages():
            for inside, _dest in package.download.items:
                self.assertFalse(inside.startswith("Storage/DEVS"), inside)
                self.assertFalse(inside.startswith("Storage/C"), inside)

    def test_the_videocore_parts_are_not_offered(self):
        for package in self.stack_packages():
            for inside, _dest in package.download.items:
                self.assertNotIn("vchiq", inside.lower())
                self.assertNotIn("videocore", inside.lower())


if __name__ == "__main__":
    unittest.main()
