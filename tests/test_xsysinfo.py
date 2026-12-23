"""xSysInfo as xSysInfo.lha lays it out."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402

ROOT = "xSysInfo-0.12.0"
#  What the archive holds that a card uses.
LAYOUT = {
    ROOT + ".info", ROOT + "/xSysInfo", ROOT + "/xSysInfo.info",
    ROOT + "/readme.txt", ROOT + "/readme.txt.info", ROOT + "/LICENSE",
    ROOT + "/Identify.LICENSE", ROOT + "/Libs/identify.library",
    ROOT + "/Catalogs/deutsch/xSysInfo.catalog",
}


class XSysInfo(unittest.TestCase):
    def setUp(self):
        self.pkg = packages.CATALOGUE_BY_KEY["xsysinfo"]

    def test_every_item_is_in_the_archive(self):
        paths = [inside for inside, _dest in self.pkg.download.items]
        paths += [inside for inside, _dest, _name in self.pkg.download.rename]
        for inside in paths:
            self.assertTrue(
                inside in LAYOUT or any(f.startswith(inside + "/")
                                        for f in LAYOUT), inside)

    def test_it_takes_identify_from_the_catalogue_not_the_archive(self):
        self.assertIn("identify", self.pkg.requires)
        self.assertFalse(any("identify.library" in inside for inside, _ in
                             self.pkg.download.items))
        self.assertIn("identify", packages.CATALOGUE_BY_KEY)

    def test_it_sits_beside_sysinfo_without_clashing(self):
        self.assertEqual(self.pkg.role, "")
        self.assertEqual(packages.refused_pairs(["sysinfo", "xsysinfo"]), [])

    def test_choosing_it_brings_identify(self):
        self.assertIn("identify", packages.expand(["xsysinfo"]))


if __name__ == "__main__":
    unittest.main()
