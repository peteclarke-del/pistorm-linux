"""Fetching pfs3aio from Aminet when a card needs a PFS3 handler.

The network is never touched: the download and the unpacking are replaced.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (builder, devices, emu68, packages,  # noqa: E402
                                 prepare, presets, rdb)
from pistorm_imager.core.util import HUNK_HEADER                     # noqa: E402

HANDLER = HUNK_HEADER + b"\0" * 60 + \
    b"$VER: Professional-File-System-III 19.2 PFS3AIO-VERSION (2.10.2018)\0"


class Quiet:
    def __init__(self):
        self.lines = []

    def log(self, message):
        self.lines.append(message)

    def step(self, *_):
        pass


class Fetching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "cache").mkdir()
        patcher = mock.patch.object(emu68, "cache_dir",
                                    return_value=self.root / "cache")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.unpacked = self.root / "unpacked"
        self.unpacked.mkdir()
        (self.unpacked / "pfs3aio").write_bytes(HANDLER)
        (self.unpacked / "pfs3aio-custom").write_bytes(b"not this one")
        self.download = mock.patch.object(
            packages, "download_archive", return_value=self.root / "a.lha")
        self.unpack = mock.patch.object(
            packages, "unpack", return_value=self.unpacked)
        self.download_mock = self.download.start()
        self.unpack.start()
        self.addCleanup(self.download.stop)
        self.addCleanup(self.unpack.stop)

    def config(self, dostype="PFS3", **kw):
        base = dict(target=str(self.root / "t.img"),
                    mode=builder.BuildMode.FRESH, install_emu68=False,
                    amiga_partitions=[builder.AmigaPartitionSpec(
                        "DH0", None, dostype, True, 0)])
        base.update(kw)
        return builder.BuildConfig(**base)

    def test_a_fetch_caches_the_handler_and_the_build_embeds_it(self):
        cfg, progress = self.config(), Quiet()
        builder.ensure_pfs3_handler(cfg, progress)
        self.assertEqual(Path(cfg.pfs3_binary).read_bytes(), HANDLER)
        self.assertEqual(presets.cached_pfs3_handler(), Path(cfg.pfs3_binary))
        self.assertEqual(progress.lines,
                         ["PFS3 handler: pfs3aio 19.2 fetched from Aminet"])
        parts = [rdb.Partition("DH0", 1, 2, rdb.DOSTYPE_PFS3)]
        drivers = builder._filesystem_drivers(cfg, parts, Quiet())
        self.assertEqual([d.seglist for d in drivers], [HANDLER])

    def test_a_failed_fetch_stops_the_build_before_the_card_is_touched(self):
        self.download_mock.return_value = None
        cfg = self.config(target="/dev/sdz", target_is_device=True)
        with mock.patch.object(builder.BuildConfig, "validate",
                               return_value=[]), \
                mock.patch.object(devices, "unmount_all") as unmount, \
                mock.patch("builtins.open") as opened:
            with self.assertRaisesRegex(RuntimeError, "pfs3aio.*FFS-INTL"):
                builder.run_build(cfg, builder.Progress())
        unmount.assert_not_called()
        opened.assert_not_called()

    def test_a_file_that_is_not_a_handler_is_refused(self):
        (self.unpacked / "pfs3aio").write_bytes(b"<html>moved</html>")
        with self.assertRaisesRegex(RuntimeError, "not a usable handler"):
            builder.ensure_pfs3_handler(self.config(), Quiet())
        self.assertIsNone(presets.cached_pfs3_handler())

    def test_validate_accepts_pfs3_with_nothing_found(self):
        self.assertFalse(any("handler" in p for p in self.config().validate()))

    def test_validate_refuses_when_nothing_can_be_fetched(self):
        with mock.patch.object(packages, "_extractor", return_value=None):
            problems = self.config().validate()
        self.assertTrue(any("PFS3" in p and "handler" in p for p in problems))

    def test_the_summary_promises_a_fetch_only_when_one_can_happen(self):
        with mock.patch.object(packages, "_extractor", return_value="7z"):
            self.assertIn("fetched from Aminet when", presets.pfs3_missing())
        with mock.patch.object(packages, "_extractor", return_value=None):
            self.assertIn("cannot be fetched", presets.pfs3_missing())

    def test_no_fetch_when_a_handler_is_given_or_cached(self):
        given = self.root / "given"
        given.write_bytes(HANDLER)
        cfg = self.config(pfs3_binary=str(given))
        builder.ensure_pfs3_handler(cfg, Quiet())
        self.assertEqual(cfg.pfs3_binary, str(given))
        self.download_mock.assert_not_called()
        presets._cache_handler(HANDLER)
        cfg, progress = self.config(), Quiet()
        builder.ensure_pfs3_handler(cfg, progress)
        self.download_mock.assert_not_called()
        self.assertEqual(progress.lines, [])
        self.assertTrue(cfg.pfs3_binary)

    def test_no_fetch_when_the_image_carries_a_handler(self):
        with mock.patch.object(builder.BuildConfig, "_hdf_pfs3_lacking",
                               return_value=[]):
            builder.ensure_pfs3_handler(
                self.config(mode=builder.BuildMode.HDF), Quiet())
        self.download_mock.assert_not_called()

    def test_an_image_without_a_handler_gets_one(self):
        with mock.patch.object(builder.BuildConfig, "_hdf_pfs3_lacking",
                               return_value=["DH0"]):
            cfg = self.config(mode=builder.BuildMode.HDF)
            builder.ensure_pfs3_handler(cfg, Quiet())
        self.assertTrue(cfg.pfs3_binary)

    def test_nothing_is_fetched_for_a_boot_only_card(self):
        config = self.config()
        config.boot_only = True
        self.assertFalse(builder._pfs3_lacking(config))  # noqa: SLF001

    def test_nothing_is_fetched_for_an_ffs_card(self):
        cfg = self.config(dostype="FFS-INTL")
        builder.ensure_pfs3_handler(cfg, Quiet())
        self.download_mock.assert_not_called()
        self.assertEqual(cfg.pfs3_binary, "")

    def test_an_extra_pfs3_drive_on_an_image_with_no_handler_gets_one(self):
        cfg = self.config(
            mode=builder.BuildMode.IMAGE, expand_to_fill=True,
            source_image=str(self.root / "card.img"), amiga_partitions=[],
            extra_partitions=[builder.AmigaPartitionSpec(
                "DH2", None, "PFS3", False, -128)])
        table = rdb.Rdb()
        with mock.patch.object(builder, "find_rdb",
                               return_value=(0, table)), \
                mock.patch("builtins.open", mock.mock_open()):
            builder.ensure_pfs3_handler(cfg, Quiet())
        self.assertTrue(cfg.pfs3_binary)

    def test_the_window_stage_fetches_as_the_user(self):
        cfg = self.config()
        staged = prepare.stage_pfs3(cfg, Quiet())
        self.assertTrue(staged.pfs3_binary)
        self.assertEqual(cfg.pfs3_binary, "")

    def test_a_split_build_fetches_before_the_boot_card_is_written(self):
        cfg = self.config(drives_target=str(self.root / "d.img"))
        self.download_mock.side_effect = RuntimeError("offline")
        with mock.patch.object(builder, "_open_target") as opened, \
                mock.patch.object(builder.BuildConfig, "validate",
                                  return_value=[]):
            with self.assertRaises(RuntimeError):
                builder._run_build(cfg, Quiet())
        opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
