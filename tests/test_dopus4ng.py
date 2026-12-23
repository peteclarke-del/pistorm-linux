"""Directory Opus 4 (DOpus4NG) beside Opus 5."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402
from pistorm_imager.core.machines import Cpu  # noqa: E402

#  What DOpus4NG.lha holds that a card uses.
LAYOUT = {
    "DOpus4NG/DirectoryOpus", "DOpus4NG/Libs/dopus.library",
    "DOpus4NG/Modules/ConfigOpus", "DOpus4NG/S/DirectoryOpus.HLP",
    "DOpus4NG/C/DOpusRT", "DOpus4NG/C/Split", "DOpus4NG/C/Combine",
    "DOpus4NG/C/Checksum",
}


class Dopus4ng(unittest.TestCase):
    def setUp(self):
        self.pkg = packages.CATALOGUE_BY_KEY["dopus4ng"]

    def test_it_comes_from_aminet_and_needs_a_68020(self):
        self.assertEqual(self.pkg.download.url,
                         "https://aminet.net/util/dopus/DOpus4NG.lha")
        self.assertEqual(self.pkg.needs_cpu, Cpu.M68020)

    def test_every_item_is_in_the_archive(self):
        for inside, _dest in self.pkg.download.items:
            self.assertTrue(
                inside in LAYOUT or any(f.startswith(inside + "/")
                                        for f in LAYOUT), inside)

    def test_the_drawer_keeps_its_own_library(self):
        self.assertIn(("DOpus4NG", "Programs/DOpus4NG"),
                      self.pkg.download.items)

    def test_it_is_independent_of_opus_5(self):
        opus5 = packages.CATALOGUE_BY_KEY["dopus5"]
        self.assertEqual(self.pkg.role, "")
        self.assertFalse(self.pkg.default)
        self.assertEqual(self.pkg.clashes, ())
        self.assertEqual(packages.refused_pairs(["dopus4ng", "dopus5"]), [])
        self.assertNotEqual(self.pkg.evidence, opus5.evidence)

    def test_it_is_refused_below_amigaos_3_0(self):
        self.assertTrue(self.pkg.os_reasons((1, 3)))
        self.assertFalse(self.pkg.os_reasons((3, 2)))


if __name__ == "__main__":
    unittest.main()
