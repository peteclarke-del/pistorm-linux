"""Reading a card back after writing it."""
import dataclasses
import io
import json
import lzma
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager import cli                                    # noqa: E402
from pistorm_imager.core import (backup, builder, devices, jobs,   # noqa: E402
                                 readback)
from pistorm_imager.core.util import Cancelled, Progress                     # noqa: E402

MIB = 1 << 20
SIZE = 4 * MIB + 4096


def pattern(size=SIZE):
    return (bytes(range(251)) * (size // 251 + 1))[:size]


def corrupting(offset):
    """A card that returns one wrong byte at ``offset``."""
    real = readback._uncached_read

    def read(fd, start, length):
        data = bytearray(real(fd, start, length))
        if start <= offset < start + length:
            data[offset - start] ^= 0x55
        return bytes(data)
    return unittest.mock.patch.object(readback, "_uncached_read", read)


class Scratch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.card = self.dir / "card"
        self.card.write_bytes(bytes(SIZE))
        self.log = []
        self.progress = Progress(on_log=self.log.append)


class TheCheck(Scratch):
    def test_a_card_that_holds_the_data_passes(self):
        data = pattern()
        with open(self.card, "r+b") as handle:
            reference = readback.copy_and_hash(
                io.BytesIO(data), handle, len(data), self.progress)
        readback.verify(str(self.card), reference, self.progress)
        self.assertTrue(any("matches" in line for line in self.log))

    def test_a_wrong_byte_is_named_by_offset(self):
        data = pattern()
        with open(self.card, "r+b") as handle:
            reference = readback.copy_and_hash(
                io.BytesIO(data), handle, len(data), self.progress)
        bad = 3 * MIB + 17
        with corrupting(bad), self.assertRaises(readback.ReadBackError) as caught:
            readback.verify(str(self.card), reference, self.progress,
                            lambda o, n: data[o:o + n])
        self.assertIn(f"{bad:,}", str(caught.exception))
        self.assertIn("fake", str(caught.exception))

    def test_a_card_that_lost_the_tail_fails(self):
        data = pattern()
        with open(self.card, "r+b") as handle:
            reference = readback.copy_and_hash(
                io.BytesIO(data), handle, len(data), self.progress)
        self.card.write_bytes(data[:2 * MIB])
        with self.assertRaisesRegex(readback.ReadBackError, f"{2 * MIB:,}"):
            readback.verify(str(self.card), reference, self.progress,
                            lambda o, n: data[o:o + n])


class WritesThroughAHandle(Scratch):
    def written(self):
        with open(self.card, "r+b") as raw:
            handle = readback.TrackedHandle(raw, self.dir)
            handle.seek(0)
            handle.write(b"a" * (2 * MIB))
            handle.seek(5000)
            handle.write(b"patched")           # over an earlier write
            handle.seek(3 * MIB)
            handle.write(b"b" * 1000)
            handle.flush()
            self.reader = handle.shadow_reader
            reference = handle.reference(self.progress)
            return reference, handle.written.runs()

    def test_overlapping_writes_are_one_range_each(self):
        _reference, runs = self.written()
        self.assertEqual(runs, [(0, 2 * MIB), (3 * MIB, 3 * MIB + 1000)])

    def test_the_later_patch_is_what_is_expected(self):
        reference, _runs = self.written()
        readback.verify(str(self.card), reference, self.progress)

    def test_a_bad_byte_in_a_patched_range_is_found(self):
        reference, _runs = self.written()
        with corrupting(5003), self.assertRaisesRegex(
                readback.ReadBackError, "byte 5,003"):
            readback.verify(str(self.card), reference, self.progress,
                            self.reader)

    def test_the_end_of_a_build_checks_a_device_and_not_a_file(self):
        config = builder.BuildConfig(target=str(self.card),
                                     target_is_device=True)
        with open(self.card, "r+b") as raw:
            handle = readback.TrackedHandle(raw, self.dir)
            handle.write(b"x" * 10000)
            builder._finish_writes(config, handle, self.progress)
        self.assertTrue(any("matches" in line for line in self.log))

    def test_a_cancel_while_reading_back_stops(self):
        with open(self.card, "r+b") as raw:
            handle = readback.TrackedHandle(raw, self.dir)
            handle.write(b"x" * (3 * MIB))
            reference = handle.reference(self.progress)
        stop = Progress(cancelled=lambda: True)
        with self.assertRaises(Exception) as caught:
            readback.verify(str(self.card), reference, stop)
        self.assertEqual(type(caught.exception).__name__, "Cancelled")


    def test_a_cancel_still_refreshes_the_partition_table(self):
        config = builder.BuildConfig(target=str(self.card),
                                     target_is_device=True)
        with open(self.card, "r+b") as raw:
            handle = readback.TrackedHandle(raw, self.dir)
            handle.write(b"x" * 10000)
            reference = handle.reference(self.progress)
        stop = Progress(cancelled=lambda: True)
        with unittest.mock.patch.object(
                devices, "reread_partition_table") as reread, \
                self.assertRaises(Cancelled):
            builder._verify_then_reread(config, reference, stop)
        reread.assert_called_once()


def shadows(directory):
    return sorted(Path(directory).glob("readback-*"))


class ACardThatLosesWrites(Scratch):
    """A card that drops writes past ``CAP``: later blocks read as earlier ones."""
    CAP = 2 * MIB

    def fake(self, handle):
        """Make the card's file look like a fake-capacity card."""
        handle.flush()
        with open(self.card, "r+b") as raw:
            head = raw.read(self.CAP)
            raw.seek(self.CAP)
            rest = SIZE - self.CAP
            raw.write((head * (rest // len(head) + 1))[:rest])

    def build(self, config=None):
        data = pattern()
        raw = open(self.card, "r+b")
        handle = readback.TrackedHandle(raw, self.dir)
        for start in range(0, SIZE, 512 * 1024):
            handle.seek(start)
            handle.write(data[start:start + 512 * 1024])
        handle.seek(10)
        handle.write(b"patch")
        handle.flush()
        return raw, handle

    def test_the_reference_is_not_read_from_the_handle(self):
        raw, handle = self.build()
        self.addCleanup(raw.close)
        self.fake(handle)
        with unittest.mock.patch.object(
                handle, "_handle", wraps=handle._handle) as inner:
            inner.read.side_effect = AssertionError("device was read")
            inner.seek.side_effect = AssertionError("device was sought")
            reference = handle.reference(self.progress)
        handle.discard()
        want = bytearray(pattern())
        want[10:15] = b"patch"
        self.assertEqual(reference[0][2], readback.block_digest(
            bytes(want[:MIB])))

    def test_the_fake_card_is_caught(self):
        raw, handle = self.build()
        self.addCleanup(raw.close)
        reference = handle.reference(self.progress)
        self.fake(handle)
        with self.assertRaisesRegex(readback.ReadBackError,
                                    f"byte {self.CAP:,}"):
            readback.verify(str(self.card), reference, self.progress,
                            handle.shadow_reader)
        handle.discard()

    def test_a_card_that_is_fine_passes(self):
        raw, handle = self.build()
        self.addCleanup(raw.close)
        reference = handle.reference(self.progress)
        readback.verify(str(self.card), reference, self.progress,
                        handle.shadow_reader)
        handle.discard()


class TheShadow(Scratch):
    def config(self):
        return builder.BuildConfig(target=str(self.card),
                                   target_is_device=True)

    def handle(self):
        raw = open(self.card, "r+b")
        self.addCleanup(raw.close)
        return readback.TrackedHandle(raw, self.dir)

    def test_it_holds_the_final_bytes_of_overlapping_writes(self):
        handle = self.handle()
        handle.write(b"aaaaaaaaaa")
        handle.seek(3)
        handle.write(b"BB")
        handle.seek(8)
        handle.write(b"ZZZZ")
        self.assertEqual(handle.shadow_reader(0, 12), b"aaaBBaaaZZZZ")
        self.assertEqual(handle.written.runs(), [(0, 12)])
        handle.discard()

    def test_a_gap_between_writes_is_not_one_range(self):
        handle = self.handle()
        handle.write(b"a")
        handle.seek(100)
        handle.write(b"b")
        self.assertEqual(handle.written.runs(), [(0, 1), (100, 101)])
        handle.discard()

    def test_writelines_is_tracked(self):
        handle = self.handle()
        handle.writelines([b"ab", b"cd"])
        self.assertEqual(handle.shadow_reader(0, 4), b"abcd")

    def test_it_is_removed_after_a_good_check(self):
        handle = self.handle()
        handle.write(b"x" * 10000)
        builder._finish_writes(self.config(), handle, self.progress)
        self.assertEqual(shadows(self.dir), [])
        self.assertTrue(any("matches" in line for line in self.log))

    def test_it_is_removed_after_a_mismatch(self):
        handle = self.handle()
        handle.write(b"x" * 10000)
        with corrupting(7), self.assertRaisesRegex(
                readback.ReadBackError, "byte 7"):
            builder._finish_writes(self.config(), handle, self.progress)
        self.assertEqual(shadows(self.dir), [])

    def test_it_is_removed_after_a_cancel(self):
        handle = self.handle()
        handle.write(b"x" * 10000)
        stop = Progress(cancelled=lambda: True)
        with unittest.mock.patch.object(
                devices, "reread_partition_table") as reread, \
                self.assertRaises(Cancelled):
            builder._finish_writes(self.config(), handle, stop)
        reread.assert_called_once()
        self.assertEqual(shadows(self.dir), [])

    def test_a_killed_build_leaves_no_file(self):
        handle = self.handle()
        handle.write(b"x" * 10000)
        self.assertTrue(handle.shadowed)
        self.assertEqual(shadows(self.dir), [])
        self.assertEqual(handle.shadow_reader(0, 3), b"xxx")
        handle.discard()

    def test_it_is_removed_when_the_device_write_fails(self):
        handle = self.handle()
        handle.write(b"x")
        with self.assertRaises(OSError), handle:
            raise OSError("gone")
        self.assertEqual(shadows(self.dir), [])

    def test_a_shadow_that_cannot_be_written_is_dropped(self):
        handle = self.handle()
        handle.write(b"x" * 10)
        with unittest.mock.patch.object(
                readback.os, "pwrite",
                side_effect=OSError(28, "No space left on device")):
            handle.write(b"y" * 10)
        handle.write(b"z" * 10)
        self.assertFalse(handle.shadowed)
        self.assertEqual(shadows(self.dir), [])
        builder._finish_writes(self.config(), handle, self.progress)
        self.assertTrue(any("not read back" in line and
                            "No space left" in line for line in self.log))
        self.assertFalse(any("matches" in line for line in self.log))

    def test_a_shadow_that_cannot_be_made_is_reported(self):
        with unittest.mock.patch.object(
                readback.tempfile, "mkstemp",
                side_effect=OSError(13, "Permission denied")):
            handle = self.handle()
        handle.write(b"x" * 10)
        builder._finish_writes(self.config(), handle, self.progress)
        self.assertTrue(any("not read back" in line and
                            "Permission denied" in line
                            for line in self.log))


class HandingOverAnImage(Scratch):
    def hand_over(self, **changes):
        image = self.dir / "image"
        image.write_bytes(pattern())
        config = builder.BuildConfig(target=str(self.card),
                                     target_is_device=True, **changes)
        with unittest.mock.patch.object(devices, "device_size",
                                        return_value=SIZE), \
                unittest.mock.patch.object(devices, "reread_partition_table"), \
                unittest.mock.patch.object(builder.subprocess, "run"):
            builder._hand_over_image(config, image, self.progress)

    def test_a_good_write_is_logged_as_checked(self):
        self.hand_over()
        self.assertTrue(any("matches" in line for line in self.log))

    def test_a_bad_card_fails_the_write(self):
        with corrupting(2 * MIB + 5), \
                self.assertRaisesRegex(readback.ReadBackError, f"{2 * MIB + 5:,}"):
            self.hand_over()

    def test_the_check_can_be_off(self):
        with corrupting(100):
            self.hand_over(verify_write=False)
        self.assertTrue(any("not read back" in line for line in self.log))

    def test_an_image_file_is_not_read_back(self):
        image = self.dir / "image"
        image.write_bytes(pattern())
        config = builder.BuildConfig(target=str(self.dir / "out"))
        with unittest.mock.patch.object(readback, "verify") as verify:
            builder._hand_over_image(config, image, self.progress)
        verify.assert_not_called()


class Restoring(Scratch):
    def restore(self, **kwargs):
        image = self.dir / "backup.img.xz"
        image.write_bytes(lzma.compress(pattern()))
        with unittest.mock.patch.object(devices, "device_size",
                                        return_value=SIZE), \
                unittest.mock.patch.object(devices, "claim_for_writing"), \
                unittest.mock.patch.object(backup.subprocess, "run"):
            backup.restore(str(image), str(self.card), is_device=True,
                           skip_checksum=True, confirmed=True,
                           progress=self.progress, **kwargs)

    def test_a_restore_is_read_back(self):
        self.restore()
        self.assertTrue(any("matches" in line for line in self.log))

    def test_a_bad_card_fails_a_restore(self):
        with corrupting(MIB), self.assertRaisesRegex(readback.ReadBackError,
                                                     "fake"):
            self.restore()

    def test_it_can_be_off(self):
        with corrupting(MIB):
            self.restore(verify_write=False)


class TheOption(Scratch):
    def test_it_is_on_by_default(self):
        self.assertTrue(builder.BuildConfig().verify_write)

    def test_it_is_saved_in_a_job(self):
        config = builder.BuildConfig(verify_write=False)
        loaded = jobs.load(jobs.save(config, self.dir / "job.json"))
        self.assertFalse(loaded.verify_write)

    def test_a_job_saved_without_it_checks(self):
        path = jobs.save(builder.BuildConfig(), self.dir / "job.json")
        payload = json.loads(path.read_text())
        del payload["config"]["verify_write"]
        path.write_text(json.dumps(payload))
        self.assertTrue(jobs.load(path).verify_write)

    def test_the_flag_turns_it_off_for_a_build(self):
        path = jobs.save(builder.BuildConfig(), self.dir / "job.json")
        for flags, expected in (([], True), (["--no-verify"], False)):
            with unittest.mock.patch.object(cli, "run_job",
                                            return_value=0) as run:
                cli.main(["build", "--job", str(path), *flags])
            self.assertEqual(run.call_args.args[0].verify_write, expected)

    def test_the_flag_turns_it_off_for_a_restore(self):
        image = self.dir / "a.img.xz"
        image.write_bytes(b"x")
        for flags, expected in (([], True), (["--no-verify"], False)):
            with unittest.mock.patch.object(cli, "run_job",
                                            return_value=0) as run:
                cli.main(["restore", str(image), str(self.dir / "t.img"),
                          "--skip-checksum", *flags])
            self.assertEqual(run.call_args.args[0].verify_write, expected)


if __name__ == "__main__":
    unittest.main()
