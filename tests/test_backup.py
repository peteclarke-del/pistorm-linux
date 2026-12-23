"""Backing a card up and writing it back, on image files."""
import dataclasses
import contextlib
import hashlib
import io
import json
import lzma
import shutil
import signal
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (backup, builder, devices, imgsrc,   # noqa: E402
                                 jobs, jobshare, mbr, plan, rdb)
from pistorm_imager import cli                                     # noqa: E402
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


class AsBuildJobs(WorkingInAFolder):
    """A backup and a restore are jobs like any other: same config, same run."""

    def backup_job(self, **given):
        fields = dict(target=str(self.card), backup_file=str(self.folder / "j"),
                      backup_format=FORMATS[0])
        fields.update(given)
        return builder.Task.BACKUP.shape(builder.BuildConfig(**fields))

    def restore_job(self, image, **given):
        fields = dict(source_image=str(image),
                      target=str(self.folder / "back.img"))
        fields.update(given)
        return builder.Task.RESTORE.shape(builder.BuildConfig(**fields))

    def test_both_are_tasks_with_nothing_of_a_build_in_them(self):
        for config in (self.backup_job(), self.restore_job("x")):
            self.assertIn(config.task, (builder.Task.BACKUP,
                                        builder.Task.RESTORE))
            self.assertFalse(config.task.writes_boot_partition)
            self.assertFalse(config.task.fills_drives)
            self.assertEqual(config.shape_problems(), [])
            self.assertEqual(config.concerns(), [])

    def test_a_backup_job_runs_and_leaves_a_file_and_its_checksum(self):
        builder.run_build(self.backup_job(backup_used_only=True), Progress())
        made = self.folder / ("j.img." + FORMATS[0])
        self.assertEqual(len(contents(made)), EXTENT)
        self.assertEqual(backup.verify(made, Progress()),
                         backup.read_sidecar(made))

    def test_a_restore_job_writes_the_card_image_back(self):
        builder.run_build(self.backup_job(), Progress())
        made = self.folder / ("j.img." + FORMATS[0])
        builder.run_build(self.restore_job(made), Progress())
        self.assertEqual((self.folder / "back.img").read_bytes(),
                         self.card.read_bytes())

    def test_a_restore_to_a_device_needs_the_confirmation_in_the_job(self):
        builder.run_build(self.backup_job(), Progress())
        made = self.folder / ("j.img." + FORMATS[0])
        device = self.folder / "card-stand-in.img"
        device.write_bytes(bytes(CARD))
        job = self.restore_job(made, target=str(device), target_is_device=True)
        with unittest.mock.patch.object(devices, "claim_for_writing") as claim:
            with self.assertRaisesRegex(RuntimeError, "confirmed"):
                builder.run_build(job, Progress())
            claim.assert_not_called()
            builder.run_build(
                dataclasses.replace(job, restore_confirmed=True), Progress())
            claim.assert_called_once()
        self.assertEqual(device.read_bytes(), self.card.read_bytes())

    def test_what_is_missing_is_said_before_anything_runs(self):
        said = " ".join(self.backup_job(backup_file="").validate())
        self.assertIn("No file chosen", said)
        said = " ".join(self.backup_job(
            backup_file=str(self.card)).validate())
        self.assertIn("cannot replace", said)
        said = " ".join(self.backup_job(backup_format="zip").validate())
        self.assertIn("xz or zst", said)
        said = " ".join(self.backup_job(target=str(self.folder / "no")).validate())
        self.assertIn("not found", said)
        self.assertIn("No backup chosen", " ".join(
            self.restore_job("").validate()))
        self.assertIn("not found", " ".join(
            self.restore_job(self.folder / "no.img.xz").validate()))

    def test_a_restore_with_no_checksum_file_is_refused_unless_waived(self):
        builder.run_build(self.backup_job(), Progress())
        made = self.folder / ("j.img." + FORMATS[0])
        backup.sidecar(made).unlink()
        self.assertIn("no checksum file", " ".join(
            self.restore_job(made).validate()))
        self.assertEqual(
            self.restore_job(made, restore_skip_checksum=True).validate(), [])

    def test_the_job_survives_being_saved_and_shared(self):
        job = self.backup_job(backup_used_only=True)
        again = jobs.from_dict(jobs.to_dict(job))
        self.assertEqual(again, job)
        self.assertIn("file to write the backup to", jobshare.needs(job))

    def test_the_dry_run_says_what_would_happen(self):
        text = plan.build_plan(self.backup_job(backup_used_only=True)).text()
        self.assertIn("last partition", text)
        self.assertIn("Nothing on it is changed", text)
        builder.run_build(self.backup_job(), Progress())
        made = self.folder / ("j.img." + FORMATS[0])
        text = plan.build_plan(self.restore_job(
            made, target="/dev/sdz", target_is_device=True)).text()
        self.assertIn("Everything on /dev/sdz is erased", text)
        self.assertIn("checksum is checked first", text)


class OnTheCommandLine(WorkingInAFolder):
    def run_cli(self, *argv, stdin_tty=False, typed=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(sys.stdin, "isatty",
                                           return_value=stdin_tty), \
                unittest.mock.patch("builtins.input", return_value=typed):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def backup_args(self, *more):
        return ["backup", str(self.card), "-o", str(self.folder / "c"),
                "--format", FORMATS[0], *more]

    def test_backup_makes_the_file_and_the_checksum(self):
        code, _out, _err = self.run_cli(*self.backup_args("--used-only"))
        self.assertEqual(code, 0)
        made = self.folder / ("c.img." + FORMATS[0])
        self.assertEqual(len(contents(made)), EXTENT)
        self.assertTrue(backup.sidecar(made).is_file())

    def test_progress_is_reported_as_json_lines(self):
        code, out, _err = self.run_cli(*self.backup_args("--progress-json"))
        self.assertEqual(code, 0)
        events = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(events[-1], {"type": "done", "value": True})
        self.assertTrue(any(e["type"] == "fraction" for e in events))

    def test_a_failure_is_reported_as_json_too(self):
        code, out, _err = self.run_cli(
            "restore", str(self.folder / "none.img.xz"), str(self.folder / "t"),
            "--progress-json", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("not found", out)

    def test_restore_writes_an_image_file_without_asking(self):
        self.run_cli(*self.backup_args())
        made = self.folder / ("c.img." + FORMATS[0])
        target = self.folder / "back.img"
        code, _out, _err = self.run_cli("restore", str(made), str(target))
        self.assertEqual(code, 0)
        self.assertEqual(target.read_bytes(), self.card.read_bytes())

    def test_restore_reports_a_damaged_backup_and_writes_nothing(self):
        self.run_cli(*self.backup_args())
        made = self.folder / ("c.img." + FORMATS[0])
        made.write_bytes(made.read_bytes()[:-3] + b"xyz")
        target = self.folder / "back.img"
        code, _out, err = self.run_cli("restore", str(made), str(target))
        self.assertEqual(code, 1)
        self.assertIn("does not match its checksum", err)
        self.assertFalse(target.exists())

    def test_restore_to_a_device_asks_first(self):
        self.run_cli(*self.backup_args())
        made = self.folder / ("c.img." + FORMATS[0])
        stand_in = self.folder / "sdz"
        stand_in.write_bytes(bytes(CARD))
        argv = ["restore", str(made), str(stand_in)]
        with unittest.mock.patch.object(devices, "is_block_device",
                                        return_value=True), \
                unittest.mock.patch.object(devices, "claim_for_writing") as claim:
            code, _o, err = self.run_cli(*argv)            # no terminal
            self.assertEqual((code, claim.called), (1, False))
            self.assertIn("--yes", err)
            code, *_ = self.run_cli(*argv, stdin_tty=True, typed="no")
            self.assertEqual((code, claim.called), (1, False))
            self.assertEqual(stand_in.read_bytes(), bytes(CARD))
            code, *_ = self.run_cli(*argv, stdin_tty=True, typed=str(stand_in))
            self.assertEqual((code, claim.called), (0, True))
        self.assertEqual(stand_in.read_bytes(), self.card.read_bytes())

    def test_yes_skips_the_question(self):
        self.run_cli(*self.backup_args())
        made = self.folder / ("c.img." + FORMATS[0])
        stand_in = self.folder / "sdz"
        stand_in.write_bytes(bytes(CARD))
        with unittest.mock.patch.object(devices, "is_block_device",
                                        return_value=True), \
                unittest.mock.patch.object(devices, "claim_for_writing"):
            code, *_ = self.run_cli("restore", str(made), str(stand_in),
                                    "--yes")
        self.assertEqual(code, 0)

    def test_a_target_too_small_is_refused_on_the_command_line(self):
        self.run_cli(*self.backup_args("--used-only"))
        made = self.folder / ("c.img." + FORMATS[0])
        small = self.folder / "small.img"
        small.write_bytes(bytes(MIB))
        code, _out, err = self.run_cli("restore", str(made), str(small))
        self.assertEqual(code, 1)
        self.assertIn("smaller than", err)
        self.assertEqual(small.stat().st_size, MIB)

    def test_a_missing_checksum_file_needs_to_be_waived_by_name(self):
        self.run_cli(*self.backup_args())
        made = self.folder / ("c.img." + FORMATS[0])
        backup.sidecar(made).unlink()
        target = self.folder / "back.img"
        code, _out, err = self.run_cli("restore", str(made), str(target))
        self.assertEqual(code, 1)
        self.assertIn("no checksum file", err)
        code, *_ = self.run_cli("restore", str(made), str(target),
                                "--skip-checksum")
        self.assertEqual(code, 0)

    def test_dry_runs_write_nothing(self):
        code, out, _err = self.run_cli(*self.backup_args("--dry-run"))
        self.assertEqual(code, 0)
        self.assertIn("is read", out)
        self.assertEqual(self.folder_files(), ["card.img"])

    def test_terminate_cancels_a_backup_and_tidies_up(self):
        before = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, before)

        def terminate_when_writing(*_args, **_kw):
            signal.raise_signal(signal.SIGTERM)

        with unittest.mock.patch.object(backup._Compressor, "write",
                                        side_effect=terminate_when_writing):
            code, _out, err = self.run_cli(*self.backup_args())
        self.assertEqual(code, 130)
        self.assertIn("Cancelled", err)
        self.assertEqual(self.folder_files(), ["card.img"])


if __name__ == "__main__":
    unittest.main()
