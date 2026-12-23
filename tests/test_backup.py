"""Backing a card up and writing it back, on image files."""
import hashlib
import lzma
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (backup, devices, imgsrc, mbr,   # noqa: E402
                                 rdb)
from pistorm_imager.core.util import Cancelled, Progress           # noqa: E402

MIB = 1 << 20
CARD = 64 * MIB
#  Two partitions, the last ending 15 MiB in; the rest of the card is empty.
EXTENT = (10240 + 20480) * 512
MARK = (5 * MIB, b"boot sector stand-in")
FORMATS = [f for f, tool in (("xz", "xz"), ("zst", "zstd"))
           if shutil.which(tool)]


class TheExpandedSizeOfAnXzFile(unittest.TestCase):
    def test_it_is_the_uncompressed_size_the_index_records(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "card.img.xz"
            with lzma.open(path, "wb") as handle:
                handle.write(bytes(3 * 1024 * 1024))
            self.assertEqual(imgsrc.inspect(path).expanded_size,
                             3 * 1024 * 1024)


def card(path="/dev/sdz", **given):
    fields = dict(path=path, name="sdz", size=8 << 30, model="Card",
                  vendor="", transport="usb", removable=True, hotplug=True,
                  read_only=False, partitions=[])
    fields.update(given)
    return devices.Device(**fields)


class ClaimingACardForWriting(unittest.TestCase):
    def claim(self, found):
        said = []
        with unittest.mock.patch.object(devices, "list_devices",
                                        return_value=found), \
                unittest.mock.patch.object(devices, "unmount_all") as unmount, \
                unittest.mock.patch.object(devices, "check_responds") as probe:
            device = devices.claim_for_writing("/dev/sdz", said.append)
        return device, unmount, probe

    def test_a_card_is_checked_unmounted_and_probed(self):
        device, unmount, probe = self.claim([card()])
        self.assertEqual(device.path, "/dev/sdz")
        unmount.assert_called_once()
        probe.assert_called_once()

    def test_a_device_that_is_not_listed_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "not a block device"):
            self.claim([card("/dev/sdy")])

    def test_a_disk_holding_the_system_is_refused(self):
        held = card(partitions=[devices.Partition(
            "/dev/sdz1", 1 << 30, "ext4", "", ["/"])])
        with self.assertRaisesRegex(RuntimeError, "Refusing"):
            self.claim([held])


def make_card(path, size=CARD):
    with open(path, "w+b") as handle:
        handle.truncate(size)
        mbr.write_table(handle, [
            mbr.MbrPartition(0, 0x80, mbr.TYPE_FAT32_LBA, 2048, 8192),
            mbr.MbrPartition(1, 0, mbr.TYPE_AMIGA, 10240, 20480)])
        handle.seek(MARK[0])
        handle.write(MARK[1])
        handle.seek(EXTENT - 4)
        handle.write(b"last")
    return Path(path)


def contents(path):
    """What a backup holds once it is decompressed."""
    stream, proc = imgsrc.open_stream(imgsrc.inspect(path))
    try:
        return stream.read()
    finally:
        stream.close()
        if proc is not None:
            proc.wait()


def cancel_after(count):
    """A Progress that asks to stop once it has been polled ``count`` times."""
    polled = []

    def cancelled():
        polled.append(1)
        return len(polled) > count
    return Progress(cancelled=cancelled)


class WorkingInAFolder(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.card = make_card(self.folder / "card.img")

    def folder_files(self):
        return sorted(p.name for p in self.folder.iterdir())


class TheUsedExtent(unittest.TestCase):
    def test_an_mbr_card_ends_where_its_last_partition_does(self):
        with tempfile.TemporaryDirectory() as folder:
            card = make_card(Path(folder) / "c.img")
            head = card.read_bytes()[:backup.HEAD]
        self.assertEqual(backup.used_extent(head, CARD), EXTENT)

    def test_it_never_exceeds_the_size_of_the_card(self):
        with tempfile.TemporaryDirectory() as folder:
            card = make_card(Path(folder) / "c.img")
            head = card.read_bytes()[:backup.HEAD]
        self.assertEqual(backup.used_extent(head, 4 * MIB), 4 * MIB)

    def test_a_bare_drive_image_ends_with_its_last_drive(self):
        geometry = rdb.Geometry()
        parts = rdb.layout(geometry, 16 * MIB // 512,
                           [("DH0", 4 * MIB, 0x50465303),
                            ("DH1", 6 * MIB, 0x50465303)])
        table = rdb.Rdb(geometry=geometry, partitions=parts,
                        cylinders=parts[-1].high_cyl + 1)
        head = table.to_bytes().ljust(backup.HEAD, b"\0")
        self.assertEqual(
            backup.used_extent(head, 64 * MIB),
            (parts[-1].high_cyl + 1) * geometry.cyl_bytes)

    def test_a_gpt_card_is_not_guessed_at(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "g.img"
            with open(path, "w+b") as handle:
                handle.truncate(CARD)
                mbr.write_table(handle, [
                    mbr.MbrPartition(0, 0, 0xEE, 1, 1000)])
            head = path.read_bytes()[:backup.HEAD]
        self.assertIsNone(backup.used_extent(head, CARD))

    def test_a_blank_card_has_no_extent(self):
        self.assertIsNone(backup.used_extent(bytes(backup.HEAD), CARD))


class BackingUp(WorkingInAFolder):
    def back_up(self, fmt, **given):
        return backup.backup(str(self.card), str(self.folder / "mine"),
                             fmt=fmt, progress=Progress(), **given)

    def test_the_backup_reads_back_as_the_card(self):
        for fmt in FORMATS:
            with self.subTest(fmt=fmt):
                made = self.back_up(fmt)
                self.assertEqual(made.name, "mine.img." + fmt)
                self.assertEqual(contents(made), self.card.read_bytes())

    def test_the_checksum_file_is_sha256sum_format(self):
        for fmt in FORMATS:
            with self.subTest(fmt=fmt):
                made = self.back_up(fmt)
                digest = hashlib.sha256(made.read_bytes()).hexdigest()
                self.assertEqual(backup.sidecar(made).read_text(),
                                 f"{digest}  {made.name}\n")

    def test_used_extent_only_stops_after_the_last_partition(self):
        for fmt in FORMATS:
            with self.subTest(fmt=fmt):
                made = self.back_up(fmt, used_only=True)
                data = contents(made)
                self.assertEqual(len(data), EXTENT)
                self.assertEqual(data, self.card.read_bytes()[:EXTENT])

    def test_a_layout_it_cannot_read_is_backed_up_whole(self):
        blank = self.folder / "blank.img"
        blank.write_bytes(bytes(2 * MIB))
        said = []
        made = backup.backup(str(blank), str(self.folder / "b"), fmt=FORMATS[0],
                             used_only=True, progress=Progress(on_log=said.append))
        self.assertEqual(len(contents(made)), 2 * MIB)
        self.assertTrue(any("whole card" in line for line in said))

    def test_a_device_is_read_like_a_file(self):
        with unittest.mock.patch.object(devices, "device_size",
                                        return_value=CARD):
            made = backup.backup(str(self.card), str(self.folder / "d"),
                                 fmt=FORMATS[0], is_device=True,
                                 progress=Progress())
        self.assertTrue(made.is_file())

    def test_a_cancel_leaves_nothing_behind(self):
        for fmt in FORMATS:
            for polls in (0, 3):
                with self.subTest(fmt=fmt, polls=polls):
                    before = self.folder_files()
                    with self.assertRaises(Cancelled):
                        backup.backup(str(self.card), str(self.folder / "x"),
                                      fmt=fmt, progress=cancel_after(polls))
                    self.assertEqual(self.folder_files(), before)

    def test_a_cancel_keeps_the_backup_that_was_already_there(self):
        made = self.back_up(FORMATS[0])
        before = made.read_bytes()
        with self.assertRaises(Cancelled):
            backup.backup(str(self.card), str(made), fmt=FORMATS[0],
                          progress=cancel_after(2))
        self.assertEqual(made.read_bytes(), before)
        self.assertEqual(backup.verify(made, Progress()),
                         backup.read_sidecar(made))

    def test_a_failing_compressor_leaves_nothing_behind(self):
        before = self.folder_files()
        with unittest.mock.patch.object(backup._Compressor, "write",
                                        side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.back_up(FORMATS[0])
        self.assertEqual(self.folder_files(), before)

    def test_it_will_not_overwrite_its_own_source(self):
        made = self.back_up(FORMATS[0])
        with self.assertRaisesRegex(RuntimeError, "own source"):
            backup.backup(str(made), str(made), fmt=FORMATS[0],
                          progress=Progress())
        with self.assertRaisesRegex(RuntimeError, "own source"):
            backup.backup(str(made), str(self.folder / "mine"),
                          fmt=FORMATS[0], progress=Progress())


class RestoringABackup(WorkingInAFolder):
    def setUp(self):
        super().setUp()
        self.made = backup.backup(str(self.card), str(self.folder / "b"),
                                  fmt=FORMATS[0], progress=Progress())
        self.target = self.folder / "target.img"

    def restore(self, **given):
        options = dict(progress=Progress())
        options.update(given)
        backup.restore(str(self.made), str(self.target), **options)

    def test_a_backup_is_written_back_as_it_was(self):
        self.restore()
        self.assertEqual(self.target.read_bytes(), self.card.read_bytes())

    def test_a_used_only_backup_restores_to_its_extent(self):
        self.made = backup.backup(str(self.card), str(self.folder / "u"),
                                  fmt=FORMATS[0], used_only=True,
                                  progress=Progress())
        self.restore()
        self.assertEqual(self.target.read_bytes(),
                         self.card.read_bytes()[:EXTENT])

    def test_it_writes_into_a_card_sized_file_without_changing_its_size(self):
        self.target.write_bytes(b"\xff" * CARD)
        self.restore()
        self.assertEqual(self.target.stat().st_size, CARD)
        self.assertEqual(self.target.read_bytes(), self.card.read_bytes())

    def test_a_changed_backup_is_refused_before_anything_is_written(self):
        self.target.write_bytes(b"precious")
        data = bytearray(self.made.read_bytes())
        data[len(data) // 2] ^= 0xFF
        self.made.write_bytes(bytes(data))
        with self.assertRaisesRegex(backup.ChecksumError, "does not match"):
            self.restore()
        self.assertEqual(self.target.read_bytes(), b"precious")

    def test_a_changed_backup_never_reaches_a_card(self):
        self.made.write_bytes(self.made.read_bytes() + b"x")
        with unittest.mock.patch.object(devices, "claim_for_writing") as claim:
            with self.assertRaises(backup.ChecksumError):
                self.restore(is_device=True, confirmed=True)
        claim.assert_not_called()

    def test_a_backup_with_no_checksum_file_is_refused(self):
        backup.sidecar(self.made).unlink()
        with self.assertRaisesRegex(backup.ChecksumError, "no usable"):
            self.restore()
        self.assertFalse(self.target.exists())

    def test_the_check_can_be_waived_by_name(self):
        backup.sidecar(self.made).unlink()
        self.restore(skip_checksum=True)
        self.assertEqual(self.target.read_bytes(), self.card.read_bytes())

    def test_a_target_smaller_than_the_extent_is_refused(self):
        self.made = backup.backup(str(self.card), str(self.folder / "u"),
                                  fmt=FORMATS[0], used_only=True,
                                  progress=Progress())
        self.target.write_bytes(b"\xaa" * (EXTENT - 512))
        with self.assertRaisesRegex(RuntimeError, "smaller than"):
            self.restore()
        self.assertEqual(self.target.read_bytes(), b"\xaa" * (EXTENT - 512))

    def test_a_target_as_big_as_the_extent_is_accepted(self):
        self.made = backup.backup(str(self.card), str(self.folder / "u"),
                                  fmt=FORMATS[0], used_only=True,
                                  progress=Progress())
        self.target.write_bytes(bytes(EXTENT))
        self.restore()
        self.assertEqual(self.target.read_bytes(),
                         self.card.read_bytes()[:EXTENT])

    def test_a_card_too_small_is_refused_before_it_is_claimed(self):
        with unittest.mock.patch.object(devices, "device_size",
                                        return_value=EXTENT - 1), \
                unittest.mock.patch.object(devices,
                                           "claim_for_writing") as claim:
            with self.assertRaisesRegex(RuntimeError, "smaller than"):
                self.restore(is_device=True, confirmed=True)
        claim.assert_not_called()

    def test_a_card_is_not_written_until_it_is_confirmed(self):
        self.target.write_bytes(b"\0" * CARD)
        with unittest.mock.patch.object(devices, "claim_for_writing") as claim:
            with self.assertRaisesRegex(RuntimeError, "confirmed"):
                self.restore(is_device=True)
        claim.assert_not_called()
        self.assertEqual(self.target.read_bytes(), bytes(CARD))

    def test_a_confirmed_card_is_claimed_like_a_build_target(self):
        self.target.write_bytes(b"\0" * CARD)
        with unittest.mock.patch.object(devices, "claim_for_writing") as claim:
            self.restore(is_device=True, confirmed=True)
        claim.assert_called_once()
        self.assertEqual(claim.call_args.args[0], str(self.target))
        self.assertEqual(self.target.read_bytes(), self.card.read_bytes())

    def test_a_cancel_removes_a_file_the_restore_made(self):
        with self.assertRaises(Cancelled):
            self.restore(progress=cancel_after(3))
        self.assertFalse(self.target.exists())

    def test_a_cancel_leaves_an_existing_target_in_place(self):
        self.target.write_bytes(bytes(CARD))
        with self.assertRaises(Cancelled):
            self.restore(progress=cancel_after(3))
        self.assertEqual(self.target.stat().st_size, CARD)

    def test_the_backup_itself_is_never_changed(self):
        before = (self.made.read_bytes(), backup.sidecar(self.made).read_text())
        self.restore()
        self.assertEqual(before, (self.made.read_bytes(),
                                  backup.sidecar(self.made).read_text()))


if __name__ == "__main__":
    unittest.main()
