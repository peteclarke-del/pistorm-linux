"""The NFS handler as nfs-handler.lha lays it out for AmigaOS 3."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402
from pistorm_imager.core.machines import Cpu  # noqa: E402

#  What the archive holds that a card uses.
LAYOUT = {
    "nfs-handler/NFSPrefs", "nfs-handler/NFSPrefs.info",
    "nfs-handler/OS3/L/nfs-handler", "nfs-handler/OS3/C/NFSDismount",
    "nfs-handler/OS3/Tools/nfsls", "nfs-handler/OS3/Tools/NotifyTest",
    "nfs-handler/OS3/Storage/DOSDrivers/NFS0",
    "nfs-handler/OS3/Storage/DOSDrivers/NFS0.info",
    "nfs-handler/OS4/L/nfs-handler", "nfs-handler/MOS/L/nfs-handler",
}


class NfsHandler(unittest.TestCase):
    def setUp(self):
        self.pkg = packages.CATALOGUE_BY_KEY["nfshandler"]
        self.items = dict(self.pkg.download.items)

    def test_every_item_is_in_the_archive(self):
        for inside in self.items:
            self.assertIn(inside, LAYOUT)

    def test_only_the_amigaos_3_files_are_taken(self):
        for inside in self.items:
            self.assertFalse(inside.startswith(("nfs-handler/OS4",
                                                "nfs-handler/MOS")), inside)

    def test_the_mountlist_waits_in_storage_until_it_is_set_up(self):
        for inside, dest in self.items.items():
            if "DOSDrivers" in inside:
                self.assertEqual(dest, "Storage/DOSDrivers")
        self.assertNotIn("Devs/DOSDrivers", self.items.values())

    def test_it_needs_a_68020_a_stack_and_mui_for_its_window(self):
        self.assertEqual(self.pkg.needs_cpu, Cpu.M68020)
        self.assertEqual(self.pkg.requires_role, (packages.ROLE_TCP_IP_STACK,))
        self.assertIn("mui", self.pkg.requires)

    def test_nothing_else_installs_an_nfs_handler(self):
        for other in packages.CATALOGUE:
            if other.key == self.pkg.key or other.download is None:
                continue
            for _inside, dest in other.download.items:
                self.assertNotEqual(dest, "Storage/DOSDrivers/NFS0")
            self.assertNotIn("L/nfs-handler", other.evidence)

    def test_it_is_refused_below_amigaos_3_1(self):
        self.assertTrue(self.pkg.os_reasons((3, 0)))
        self.assertFalse(self.pkg.os_reasons((3, 1)))


if __name__ == "__main__":
    unittest.main()
