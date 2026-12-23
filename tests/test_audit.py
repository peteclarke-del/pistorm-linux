"""Checks made before a build starts, and how the window follows a task."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder, packages                  # noqa: E402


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


    def test_a_job_naming_only_the_disc_is_checked_too(self):
        from unittest import mock
        from pistorm_imager.core import amigacd
        match = mock.Mock(release=amigacd.RELEASES_BY_KEY["3.5"])
        cfg = self.config()
        with mock.patch.object(amigacd, "identify", return_value=match):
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


class NewestStableTooOld(unittest.TestCase):
    def test_build_refuses_when_stable_is_older_than_a_package_needs(self):
        from unittest import mock
        from pistorm_imager.core import emu68
        cfg = builder.BuildConfig(
            target="t.img", mode=builder.BuildMode.FRESH, pi_model="pi4",
            package_keys=["neptune"], install_emu68=True, release_tag="")
        old = mock.Mock(tag="v1.0.7", prerelease=False)
        with mock.patch.object(emu68, "fetch_releases", return_value=[old]), \
                mock.patch.object(emu68, "has_variant", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "needs Emu68 1.1"):
                builder._prepare_emu68(cfg, Path(tempfile.gettempdir()),
                                       builder.Progress())


class CheckedBeforeTheCardIsTouched(unittest.TestCase):
    def test_too_old_stable_stops_the_build_before_any_device_work(self):
        from unittest import mock
        from pistorm_imager.core import devices, emu68
        cfg = builder.BuildConfig(
            target="/dev/sdz", target_is_device=True,
            mode=builder.BuildMode.FRESH, pi_model="pi4",
            package_keys=["neptune"], install_emu68=True, release_tag="")
        old = mock.Mock(tag="v1.0.7", prerelease=False)
        with mock.patch.object(emu68, "fetch_releases", return_value=[old]), \
                mock.patch.object(emu68, "has_variant", return_value=True), \
                mock.patch.object(builder.BuildConfig, "validate",
                                  return_value=[]), \
                mock.patch.object(devices, "unmount_all") as unmount:
            with self.assertRaisesRegex(RuntimeError, "needs Emu68 1.1"):
                builder.run_build(cfg, builder.Progress())
        unmount.assert_not_called()


class SavedJobsAndUnknownKeys(unittest.TestCase):
    def test_a_job_with_a_later_field_still_loads(self):
        from pistorm_imager.core import jobs
        payload = jobs.to_dict(builder.BuildConfig(
            target="/tmp/x.img", amiga_partitions=[
                builder.AmigaPartitionSpec(name="DH0")]))
        payload["config"]["boot_options"]["future_field"] = 1
        payload["config"]["amiga_partitions"][0]["future_field"] = 2
        jobs.from_dict(payload)

    def test_concerns_survive_an_unknown_package(self):
        cfg = builder.BuildConfig(
            target="/tmp/x.img",
            package_keys=["bogus", "neptune", "poseidon"])
        cfg.concerns()

    def test_validate_names_unknown_keys_and_a_kernel_for_the_wrong_board(self):
        cfg = builder.BuildConfig(
            target="/tmp/x.img", package_keys=["bogus"],
            boot_addons=["nope"], os_cd_release="9.9")
        text = " ".join(cfg.validate())
        for word in ("software: bogus", "add-on: nope", "release: 9.9"):
            self.assertIn(word, text)
        cfg = builder.BuildConfig(target="/tmp/x.img", variant="raspi",
                                  kernel_key="rangeops", release_tag="v1.1")
        self.assertTrue(any("no build for" in p for p in cfg.validate()))
        cfg = builder.BuildConfig(target="/tmp/x.img", kernel_key="zzz")
        self.assertTrue(any("zzz" in p for p in cfg.validate()))


class Pfs3NeedsItsHandler(unittest.TestCase):
    def test_a_new_card_with_pfs3_and_no_handler_is_refused_when_none_can_be_fetched(self):
        from unittest import mock
        cfg = builder.BuildConfig(
            target="/tmp/x.img", mode=builder.BuildMode.FRESH,
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0)])
        with mock.patch.object(builder, "_pfs3_fetchable", return_value=False):
            self.assertTrue(any("PFS3" in p and "handler" in p
                                for p in cfg.validate()))

    def test_the_default_drive_needs_no_handler(self):
        cfg = builder.BuildConfig(target="/tmp/x.img")
        self.assertEqual(cfg.amiga_partitions[0].dostype, "FFS-INTL")
        self.assertFalse(any("handler" in p for p in cfg.validate()))


class UpdateNeedsTheImageToExist(unittest.TestCase):
    def test_an_update_of_a_missing_image_is_refused(self):
        cfg = builder.Task.UPDATE.shape(
            builder.BuildConfig(target="/nonexistent/card.img"))
        self.assertTrue(any("does not exist" in p for p in cfg.validate()))


class ALibraryLaidOverAnother(unittest.TestCase):
    def test_a_package_needing_the_library_is_accepted_with_the_newer(self):
        for keys in (["amissl6", "yam"], ["amissl", "amissl6", "yam"],
                     ["amissl6", "amissl", "yam"]):
            self.assertEqual(packages.refused_pairs(keys), [], keys)
            cfg = builder.BuildConfig(target="/tmp/x.img", package_keys=keys)
            self.assertFalse(any("cannot be on a card" in p
                                 for p in cfg.validate()), keys)

    def test_expand_keeps_both_and_what_is_needed(self):
        out = packages.expand(["amissl6", "yam"])
        for key in ("amissl", "amissl6", "yam"):
            self.assertIn(key, out)


class SuggestedCardsCanGetOnline(unittest.TestCase):
    def test_the_suggested_stack_is_one_that_can_be_fetched(self):
        from pistorm_imager.core import machines
        out = packages.suggested(
            machines.MACHINES_BY_KEY["a1200"], machines.Display.RTG_HDMI,
            networking=True, pi=machines.Pi.PI4, emu68_tag="v1.1")
        stacks = [k for k in out if packages.CATALOGUE_BY_KEY[k].role
                  == packages.ROLE_TCP_IP_STACK]
        self.assertEqual(len(stacks), 1)
        self.assertFalse(packages.CATALOGUE_BY_KEY[stacks[0]].download.manual)
        self.assertTrue(set(packages.to_get_online(
            machines.MACHINES_BY_KEY["a1200"], machines.Display.RTG_HDMI,
            pi=machines.Pi.PI4, emu68_tag="v1.1")) <= set(out))


class ABareRaspberryPiHasOnlyHdmi(unittest.TestCase):
    def test_native_video_on_a_machine_with_no_chipset_is_refused(self):
        cfg = builder.BuildConfig(
            target="/tmp/x.img", machine_key="raspi",
            package_display="native", package_chipset="none")
        self.assertTrue(any("HDMI" in p for p in cfg.validate()))
        cfg.package_display = "rtg"
        self.assertFalse(any("HDMI" in p for p in cfg.validate()))


class Pfs3HandlerInEveryMode(unittest.TestCase):
    def _pfs3(self, **kw):
        return builder.BuildConfig(
            target="/tmp/x.img", amiga_partitions=[
                builder.AmigaPartitionSpec("DH0", None, "PFS3", True, 0)],
            **kw)

    def test_a_drive_image_with_pfs3_and_no_handler_is_refused_when_none_can_be_fetched(self):
        from unittest import mock
        cfg = self._pfs3(mode=builder.BuildMode.HDF)
        with mock.patch.object(builder, "_pfs3_fetchable", return_value=False):
            self.assertTrue(any("PFS3" in p and "handler" in p
                                for p in cfg.validate()))

    def test_a_pfs3_extra_partition_needs_a_handler_when_none_can_be_fetched(self):
        from unittest import mock
        cfg = builder.BuildConfig(
            target="/tmp/x.img", mode=builder.BuildMode.FRESH,
            expand_to_fill=True, extra_partitions=[builder.AmigaPartitionSpec(
                "DH2", None, "PFS3", False, -128)])
        with mock.patch.object(builder, "_pfs3_fetchable", return_value=False):
            self.assertTrue(any("DH2" in p and "handler" in p
                                for p in cfg.validate()))

    def test_extra_partitions_on_an_existing_rdb_skip_pfs3_without_a_handler(self):
        import tempfile
        from pistorm_imager.core import mbr
        from pistorm_imager.core.builder import MIB, SECTOR
        size = 512 * MIB
        cfg = builder.BuildConfig(
            target="/tmp/x.img", mode=builder.BuildMode.IMAGE,
            extra_partitions=[builder.AmigaPartitionSpec(
                "DH2", None, "PFS3", False, -128)])
        logs = []

        class P:
            def step(self, *_): pass
            def log(self, m): logs.append(m)
        with tempfile.TemporaryFile() as handle:
            handle.truncate(size)
            mbr.write_table(handle, [mbr.MbrPartition(
                0, 0, mbr.TYPE_AMIGA, 2048, size // SECTOR - 2048)])
            table = builder._build_rdb(cfg, size // SECTOR - 2048, P())
            table.write(handle, 2048 * SECTOR)
            builder._expand(handle, cfg, size * 2, P())
        self.assertTrue(any("no PFS3 handler" in m for m in logs), logs)
