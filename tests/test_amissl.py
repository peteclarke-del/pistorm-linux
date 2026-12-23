"""AmiSSL 5 and AmiSSL 6: two releases of one library, one per card."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder, machines, packages  # noqa: E402

#  What AmiSSL-6.2-OS3.lha holds, less the certificates and the icons.
LAYOUT = {
    "AmiSSL/C/AmigaOS3/OpenSSL", "AmiSSL/C/openssl.cnf", "AmiSSL/C/CA.pl",
    "AmiSSL/C/tsget.pl", "AmiSSL/Certs/9ef4a08a.0",
    "AmiSSL/Doc/AmiSSL.doc", "AmiSSL/Doc/OpenSSL.doc",
    "AmiSSL/Libs/AmigaOS3/amisslmaster.library",
    "AmiSSL/Libs/AmigaOS3/AmiSSL/68020-40/amissl_v41x.library",
    "AmiSSL/Libs/AmigaOS3/AmiSSL/68060/amissl_v41x.library",
}


class TheCatalogue(unittest.TestCase):
    def setUp(self):
        self.v5 = packages.CATALOGUE_BY_KEY["amissl"]
        self.v6 = packages.CATALOGUE_BY_KEY["amissl6"]

    def test_version_5_stays_the_default(self):
        self.assertTrue(self.v5.default)
        self.assertFalse(self.v6.default)

    def test_they_do_one_job_and_are_exclusive(self):
        self.assertEqual(self.v5.role, self.v6.role)
        self.assertIn(self.v6.role, packages.EXCLUSIVE_ROLES)

    def test_version_6_is_laid_out_and_started_like_version_5(self):
        self.assertEqual(self.v6.startup, self.v5.startup)
        self.assertEqual(self.v6.evidence, self.v5.evidence)
        self.assertEqual(self.v6.download.items, self.v5.download.items)
        self.assertEqual(self.v6.download.cpu_items,
                         self.v5.download.cpu_items)
        self.assertTrue(self.v6.download.where.endswith(
            "/jens-maus/amissl/releases/download/6.2/AmiSSL-6.2-OS3.lha"))

    def test_every_item_is_in_the_archive(self):
        inside = {path.removeprefix("AmiSSL/") for path in LAYOUT}
        for cpu in (machines.Cpu.M68020, machines.Cpu.M68060):
            for item, _to in self.v6.archive(cpu).items:
                with self.subTest(item=item, cpu=cpu):
                    self.assertTrue(
                        any(path == item or path.startswith(item + "/")
                            for path in inside))

    def test_each_keeps_its_drawer(self):
        self.assertTrue(packages.owns_drawer("amissl", "AmiSSL"))
        self.assertTrue(packages.owns_drawer("amissl6", "AmiSSL"))

    def test_it_is_fetched_into_the_one_drawer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "unpacked"
            for name in LAYOUT:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            with mock.patch.object(packages, "download_archive",
                                   return_value=Path(tmp) / "a.lha"), \
                    mock.patch.object(packages, "unpack",
                                      return_value=root):
                pairs = packages.fetch(self.v6, mock.Mock(),
                                       machines.Cpu.M68060)
        libs = [(Path(src).name, dest) for src, dest in pairs
                if Path(src).parent.name == "AmiSSL"
                and Path(src).parent.parent.name == "AmigaOS3"]
        self.assertEqual(libs, [("68060", "AmiSSL/Libs/AmiSSL")])
        self.assertIn(("AmiSSL/Certs"), [dest for _src, dest in pairs])


class OnlyOne(unittest.TestCase):
    def test_the_first_named_wins(self):
        self.assertEqual(packages.settle_alternatives(["amissl6", "amissl"]),
                         ["amissl6"])
        self.assertEqual(packages.settle_alternatives(["amissl", "amissl6"]),
                         ["amissl"])

    def test_a_saved_choice_of_version_5_stays(self):
        self.assertEqual(packages.expand(["amissl"]), ["amissl"])

    def test_the_builder_says_which_is_installed(self):
        config = builder.BuildConfig(target="/tmp/x", machine_key="a500",
                                     pi_model="pi4",
                                     package_keys=["amissl6", "amissl"])
        said = " ".join(config.concerns())
        self.assertIn("cannot share a card; only AmiSSL 6 is installed", said)
        self.assertNotIn("will carry two", said)


class ThingsBuiltForVersion5(unittest.TestCase):
    def test_yam_is_refused_with_version_6(self):
        said = packages.refused_pairs(["amissl6", "yam"])
        self.assertEqual(len(said), 1)
        self.assertIn("AmiSSL 5", said[0])
        self.assertEqual(packages.refused_pairs(["yam", "amissl6"]), said)

    def test_yam_with_version_5_is_fine(self):
        self.assertEqual(packages.refused_pairs(["yam"]), [])
        self.assertEqual(packages.refused_pairs(["yam", "amissl"]), [])
        self.assertEqual(packages.refused_pairs(["amissl6"]), [])

    def test_the_build_refuses_the_pair(self):
        config = builder.BuildConfig(target="/tmp/x", machine_key="a1200",
                                     pi_model="pi4",
                                     package_keys=["amissl6", "yam"])
        self.assertTrue(any("YAM" in p and "AmiSSL 6" in p
                            for p in config.validate()))


if __name__ == "__main__":
    unittest.main()
