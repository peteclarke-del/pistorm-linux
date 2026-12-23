"""AmiSSL 6 laid over AmiSSL 5, which stays on the card."""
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

    def test_version_6_sits_on_version_5(self):
        self.assertEqual(self.v6.requires, ("amissl",))
        self.assertEqual(self.v6.role, "")
        self.assertEqual(self.v6.startup, ())
        self.assertEqual(self.v6.clashes, ())
        self.assertEqual(self.v6.evidence,
                         ("AmiSSL/Libs/AmiSSL/amissl_v41x.library",))
        self.assertIn("on top of AmiSSL 5", self.v6.note)
        self.assertIn("built for AmiSSL 5 keep working", self.v6.description)

    def test_version_6_is_laid_out_like_version_5(self):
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

    def test_the_pair_owns_the_drawer_and_moves_with_it(self):
        self.assertTrue(packages.owns_drawer("amissl", "AmiSSL"))
        self.assertTrue(packages.owns_drawer("amissl6", "AmiSSL"))

    def test_an_unrelated_user_of_a_drawer_breaks_ownership(self):
        shared = packages.top_drawers(self.v5)
        other = mock.Mock(key="other", requires=(), role="")
        with mock.patch.object(packages, "CATALOGUE",
                               list(packages.CATALOGUE) + [other]), \
                mock.patch.dict(packages.CATALOGUE_BY_KEY, {"other": other}), \
                mock.patch.object(packages, "top_drawers",
                                  side_effect=lambda p: shared
                                  if p is other or p.key.startswith("amissl")
                                  else set()):
            self.assertFalse(packages.owns_drawer("amissl", "AmiSSL"))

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


class OnTopOfVersion5(unittest.TestCase):
    def test_choosing_6_brings_5_and_yam_is_accepted(self):
        out = packages.expand(["amissl6", "yam"])
        for key in ("amissl", "amissl6", "yam"):
            self.assertIn(key, out)
        self.assertEqual(packages.refused_pairs(["amissl6", "yam"]), [])
        self.assertEqual(packages.settle_alternatives(["amissl", "amissl6"]),
                         ["amissl", "amissl6"])

    def test_the_build_carries_both_without_comment(self):
        config = builder.BuildConfig(target="/tmp/x", machine_key="a1200",
                                     pi_model="pi4",
                                     package_keys=["amissl6", "yam"])
        self.assertFalse(any("AmiSSL" in p for p in config.validate()))
        self.assertFalse(any("AmiSSL" in c for c in config.concerns()))


class WhereBothCarryAFile(unittest.TestCase):
    """The files AmiSSL 6 and AmiSSL 5 both put in the drawer."""

    def lib(self, major, minor):
        return (b"\x00\x00\x03\xf3" + b"\0" * 32
                + f"amisslmaster.library {major}.{minor} (1.1.2020)".encode()
                + b"\0")

    def stage(self, tmp):
        v5, v6 = (packages.CATALOGUE_BY_KEY[k] for k in ("amissl", "amissl6"))
        overlays, credit = [], {}
        for package, version in ((v5, (5, 20)), (v6, (6, 2))):
            home = Path(tmp) / package.key
            for name, data in (
                    ("amisslmaster.library", self.lib(*version)),
                    ("OpenSSL", b"\x00\x00$VER: OpenSSL %d.%d\x00" % version)):
                (home / "f").mkdir(parents=True, exist_ok=True)
                (home / "f" / name).write_bytes(data)
                dest = "AmiSSL/Libs" if name.endswith("library") else "AmiSSL"
                pair = (str(home / "f" / name), dest)
                overlays.append(pair)
                credit[pair] = package.key
            (home / "Certs").mkdir()
            (home / "Certs" / "a.0").write_bytes(b"cert")
            pair = (str(home / "Certs"), "AmiSSL/Certs")
            overlays.append(pair)
            credit[pair] = package.key
        return overlays, credit

    def test_the_newer_copy_of_each_file_is_installed(self):
        from pistorm_imager.core import compat
        from pistorm_imager.core.util import Progress
        with tempfile.TemporaryDirectory() as tmp:
            overlays, credit = self.stage(tmp)
            for order in (overlays, overlays[::-1]):
                ordered = builder._layered_first(order, credit)
                fixer = compat.Compatibility(Progress())
                beaten = builder._settle_clashes(ordered, credit, fixer,
                                                 Progress())
                #  The older copy of each named file is the one dropped, so
                #  both packages stay and each keeps the rest it carries.
                self.assertEqual(
                    {Path(src).parent.parent.name + "/" + Path(src).name
                     for src, _dest in beaten},
                    {"amissl/amisslmaster.library", "amissl/OpenSSL"})
                kept = [p for p in ordered if p not in beaten]
                self.assertTrue(any(credit[p] == "amissl" for p in kept))
                self.assertTrue(any(credit[p] == "amissl6" for p in kept))
                #  The certificates are a merged tree, where the first one
                #  written is kept: AmiSSL 6's goes first.
                trees = [credit[p] for p in kept if p[1] == "AmiSSL/Certs"]
                self.assertEqual(trees, ["amissl6", "amissl"])


if __name__ == "__main__":
    unittest.main()
