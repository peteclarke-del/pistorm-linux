"""Directory Opus 5 as DOpus5_os3.lha lays it out."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402
from pistorm_imager.core.machines import Cpu  # noqa: E402

#  What the archive holds that a card uses.
LAYOUT = {
    "DOpus5.info", "DOpus5/DirectoryOpus", "DOpus5/DirectoryOpus.info",
    "DOpus5/Libs/dopus5.library", "DOpus5/C/LoadDB",
    "DOpus5/C/LoadDOpusLib", "DOpus5/C/DOpusRT5", "DOpus5/C/viewfont",
    "DOpus5/WBStartup/Opus5_Startup",
}


class Dopus5(unittest.TestCase):
    def setUp(self):
        self.pkg = packages.CATALOGUE_BY_KEY["dopus5"]

    def test_it_is_the_current_release_for_a_68020(self):
        self.assertEqual(self.pkg.download.url,
                         "https://aminet.net/util/dopus/DOpus5_os3.lha")
        self.assertEqual(self.pkg.needs_cpu, Cpu.M68020)

    def test_every_item_is_in_the_archive(self):
        for inside, _dest in self.pkg.download.items:
            self.assertTrue(
                inside in LAYOUT or any(f.startswith(inside + "/")
                                        for f in LAYOUT), inside)

    def test_the_assign_and_command_path_point_at_the_installed_drawer(self):
        drawer = dict(self.pkg.download.items)["DOpus5"]
        self.assertEqual(self.pkg.startup[0],
                         f"Assign DOpus5: SYS:{drawer}")
        self.assertIn("Path DOpus5:C ADD", self.pkg.startup)
        self.assertEqual(self.pkg.evidence, (drawer + "/DirectoryOpus",))

    def test_it_is_refused_below_amigaos_3_1(self):
        self.assertTrue(self.pkg.os_reasons((3, 0)))
        self.assertFalse(self.pkg.os_reasons((3, 1)))


if __name__ == "__main__":
    unittest.main()
