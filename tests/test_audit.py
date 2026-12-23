"""Checks made before a build starts, and how the window follows a task."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder                              # noqa: E402


class CdRequirements(unittest.TestCase):
    def config(self, **kw):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cd = Path(self.tmp.name) / "cd.iso"
        cd.write_bytes(b"x")
        base = dict(target=str(Path(self.tmp.name) / "t.img"),
                    mode=builder.BuildMode.FRESH, os_cd=str(cd),
                    machine_key="a500", accelerator="stock",
                    install_emu68=False)
        base.update(kw)
        return builder.BuildConfig(**base)

    def test_famios_on_a_stock_a500_is_refused_up_front(self):
        cfg = self.config(os_cd_release="3.2", os_cd_options=["famios"],
                          famios_licence_accepted=True)
        self.assertTrue(any("FamiOS needs" in p for p in cfg.validate()))

    def test_release_needing_a_68020_is_refused(self):
        cfg = self.config(os_cd_release="3.5")
        self.assertTrue(any("MC68020" in p for p in cfg.validate()))


class SuggestedRtg(unittest.TestCase):
    def test_both_outputs_keep_picasso96(self):
        from pistorm_imager.core import machines, packages
        for display in (packages.Display.BOTH, packages.Display.FRAMETHROWER):
            got = packages.suggested(machines.MACHINES_BY_KEY["a1200"],
                                     display, pi=None)
            self.assertIn("picasso96", got, display)
            self.assertNotIn("fblit", got, display)


class UnverifiedEmu68(unittest.TestCase):
    def config(self, tag):
        return builder.BuildConfig(
            target="t.img", mode=builder.BuildMode.FRESH, pi_model="pi4",
            package_keys=["neptune", "genet"], boot_addons=["agapistorm"],
            install_emu68=True, release_tag=tag)

    def test_empty_tag_is_said(self):
        said = self.config("").concerns()
        self.assertTrue(any("No Emu68 release is chosen" in c
                            and "Neptune" in c for c in said), said)

    def test_a_chosen_tag_is_not(self):
        said = self.config("v1.1.0-beta").concerns()
        self.assertFalse(any("No Emu68 release is chosen" in c
                             for c in said))


if __name__ == "__main__":
    unittest.main()
