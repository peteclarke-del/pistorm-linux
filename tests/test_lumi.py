"""The Lumi picture datatypes."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402
from pistorm_imager.core.machines import Cpu  # noqa: E402


def layout(name: str) -> set[str]:
    """What LumiNAME.lha holds that a card uses."""
    drawer = f"Lumi{name}"
    low = name.lower()
    files = {f"{drawer}/Devs/DataTypes/{drawer}",
             f"{drawer}/Devs/DataTypes/{drawer}.info"}
    for suffix in ("", "-68030", "-68040", "-68060", "-68080"):
        files.add(f"{drawer}/Classes/DataTypes{suffix}/lumi{low}.datatype")
    return files


class TheFormats(unittest.TestCase):
    def test_each_is_a_package_that_comes_from_aminet(self):
        for name, *_rest in packages.LUMI_FORMATS:
            pkg = packages.CATALOGUE_BY_KEY[f"lumi{name.lower()}"]
            self.assertEqual(pkg.download.url,
                             f"https://aminet.net/util/dtype/Lumi{name}.lha")

    def test_every_path_is_in_the_archive_for_every_processor(self):
        for name, *_rest in packages.LUMI_FORMATS:
            pkg = packages.CATALOGUE_BY_KEY[f"lumi{name.lower()}"]
            for cpu in (Cpu.M68020, Cpu.M68030, Cpu.M68040, Cpu.M68060):
                items = pkg.download.for_cpu(cpu).items
                self.assertEqual(len(items), 3, (name, cpu))
                for inside, _dest in items:
                    self.assertIn(inside, layout(name), (name, cpu))

    def test_the_class_is_the_build_for_the_processor(self):
        pkg = packages.CATALOGUE_BY_KEY["lumipng"]
        self.assertIn(("LumiPNG/Classes/DataTypes-68040/lumipng.datatype",
                       "Classes/DataTypes"),
                      pkg.download.for_cpu(Cpu.M68040).items)
        self.assertIn(("LumiPNG/Classes/DataTypes/lumipng.datatype",
                       "Classes/DataTypes"),
                      pkg.download.for_cpu(Cpu.M68020).items)

    def test_they_are_off_by_default_and_need_picture_v43_and_a_68020(self):
        for name, *_rest in packages.LUMI_FORMATS:
            pkg = packages.CATALOGUE_BY_KEY[f"lumi{name.lower()}"]
            self.assertFalse(pkg.default)
            self.assertEqual(pkg.needs_cpu, Cpu.M68020)
            self.assertIn("picturedt43", packages.expand([pkg.key]))


class PngHasTwoDatatypes(unittest.TestCase):
    def test_lumipng_and_warppng_are_exclusive_alternatives(self):
        warp = packages.CATALOGUE_BY_KEY["warppng"]
        lumi = packages.CATALOGUE_BY_KEY["lumipng"]
        self.assertEqual(warp.role, lumi.role)
        self.assertIn(lumi.role, packages.EXCLUSIVE_ROLES)
        self.assertEqual(packages.settle_alternatives(["lumipng", "warppng"]),
                         ["lumipng"])

    def test_warppng_stays_the_default(self):
        self.assertTrue(packages.CATALOGUE_BY_KEY["warppng"].default)
        self.assertFalse(packages.CATALOGUE_BY_KEY["lumipng"].default)

    def test_other_formats_exclude_nothing(self):
        self.assertEqual(packages.CATALOGUE_BY_KEY["lumiavif"].role, "")

    def test_each_wants_os_3_5_for_picture_datatype_v43(self):
        for name, *_rest in packages.LUMI_FORMATS:
            pkg = packages.CATALOGUE_BY_KEY[f"lumi{name.lower()}"]
            self.assertEqual([a.below for a in pkg.os_advice], ["3.5"])
            self.assertIn("V43", pkg.os_advice[0].why)


if __name__ == "__main__":
    unittest.main()
