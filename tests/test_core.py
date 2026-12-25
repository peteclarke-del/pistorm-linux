"""Unit tests for the parts that write bytes to a card.

Run with:  python3 -m unittest discover -s tests -v
"""
import dataclasses
import hashlib
import io
import os
import struct
import subprocess
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import machines  # noqa: E402
from pistorm_imager.core import bootcfg, builder, compat, emu68, fat32, jobs, kickstart, mbr, packages, rdb  # noqa: E402
from pistorm_imager.core.util import GIB, MIB, Progress, parse_size  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from emu68_stub import EMU68  # noqa: E402

QUIET = Progress()


class _Scratch(unittest.TestCase):
    """Base class giving each test a temporary directory that is cleaned up.

    The full-build tests each write a multi-gigabyte sparse card image; left
    behind, a few runs quietly fill /tmp.
    """

    def pfs3(self) -> str:
        """A stand-in PFS3 handler, so partitions using it validate."""
        path = self.scratch() / "pfs3aio"
        path.write_bytes(b"\x00\x00\x03\xf3" + b"\x00" * 512)
        return str(path)

    def scratch(self) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="pistorm-test-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        return folder



def make_fat32(folder: Path, size: int) -> Path:
    path = folder / "fat.img"
    with open(path, "wb") as handle:
        handle.truncate(size)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "TEST", str(path)],
                   check=True, capture_output=True)
    return path


class TestSizes(_Scratch):
    def test_parse_size(self):
        self.assertEqual(parse_size("256M"), 256 * MIB)
        self.assertEqual(parse_size("1.5G"), int(1.5 * GIB))
        self.assertEqual(parse_size("2048"), 2048 * MIB)  # bare numbers are MiB
        self.assertEqual(parse_size("512K"), 512 * 1024)

    def test_decimal_and_binary_units_differ(self):
        """A card sold as 32 GB is not 32 GiB, and the gap is over 2 GB."""
        self.assertEqual(parse_size("32GB"), 32 * 1000 ** 3)
        self.assertEqual(parse_size("32GiB"), 32 * GIB)
        self.assertEqual(parse_size("32G"), 32 * GIB)
        self.assertGreater(parse_size("32GiB") - parse_size("32GB"), 2 * 10 ** 9)

    def test_an_image_sized_in_gb_fits_the_card_it_names(self):
        from pistorm_imager.core.util import fits_card
        self.assertTrue(fits_card(parse_size("32GB"), 32))
        self.assertFalse(fits_card(parse_size("32GiB"), 32),
                         "a 32 GiB image is too big for a 32 GB card")

    def test_gb_is_not_silently_misread(self):
        """It used to raise, and the caller fell back to a default size."""
        for text in ("64GB", "1.5GB", "512MB", "2TB"):
            self.assertGreater(parse_size(text), 0, text)

    def test_nonsense_is_refused_rather_than_guessed(self):
        for text in ("", "banana", "12X", "-5G"):
            with self.assertRaises(ValueError, msg=text):
                parse_size(text)


class TestFat32(_Scratch):
    def setUp(self):
        self.path = make_fat32(self.scratch(), 96 * MIB)
        self.handle = open(self.path, "r+b")
        self.fs = fat32.Fat32(self.handle)

    def tearDown(self):
        self.handle.close()

    def test_write_and_read_back(self):
        payload = os.urandom(1_500_000)
        self.fs.write_bytes("kick.rom", payload)
        self.assertEqual(self.fs.read_bytes("kick.rom"), payload)

    def test_long_file_names_survive(self):
        name = "bcm2711-rpi-4-b.dtb"
        self.fs.write_bytes(name, b"x" * 100)
        self.assertIn(name, [e.name for e in self.fs.listdir("/")])

    def test_lower_case_short_names_keep_their_case(self):
        self.fs.write_bytes("config.txt", b"a=1\n")
        self.fs.makedirs("kick")
        names = [e.name for e in self.fs.listdir("/")]
        self.assertIn("config.txt", names)
        self.assertIn("kick", names)

    def test_overwrite_frees_the_old_chain(self):
        self.fs.write_bytes("a.bin", b"x" * (200 * 1024))
        free_before = self.fs.free_bytes
        self.fs.write_bytes("a.bin", b"y" * (200 * 1024))
        self.assertEqual(self.fs.read_bytes("a.bin"), b"y" * (200 * 1024))
        self.assertEqual(self.fs.free_bytes, free_before)

    def test_subdirectories(self):
        self.fs.makedirs("a/b/c")
        self.fs.write_bytes("a/b/c/deep.txt", b"hello")
        self.assertEqual(self.fs.read_bytes("a/b/c/deep.txt"), b"hello")

    def test_fsck_is_happy(self):
        for index in range(30):
            self.fs.write_bytes(f"file-with-a-long-name-{index}.dat",
                                os.urandom(20_000))
        self.fs.flush()
        self.handle.flush()
        os.fsync(self.handle.fileno())
        result = subprocess.run(["fsck.vfat", "-n", str(self.path)],
                                capture_output=True, text=True)
        combined = result.stdout + result.stderr
        #  A stale free-cluster count is expected: we deliberately invalidate it.
        noise = [line for line in combined.splitlines()
                 if line.strip() and "Free cluster summary" not in line
                 and not line.startswith("fsck.fat")
                 and " files, " not in line]
        self.assertEqual(noise, [], combined)


class TestMbr(_Scratch):
    def test_round_trip(self):
        buffer = io.BytesIO(bytearray(1 * MIB))
        parts = [
            mbr.MbrPartition(0, 0x80, mbr.TYPE_FAT32_LBA, 8192, 524288),
            mbr.MbrPartition(1, 0x00, mbr.TYPE_AMIGA, 532480, 1000000),
        ]
        mbr.write_table(buffer, parts)
        back = mbr.read_table(buffer)
        self.assertEqual(back[0].type_id, mbr.TYPE_FAT32_LBA)
        self.assertEqual(back[0].start_lba, 8192)
        self.assertEqual(back[1].type_id, mbr.TYPE_AMIGA)
        self.assertEqual(back[1].sector_count, 1000000)
        self.assertTrue(back[2].empty)


class TestRdb(_Scratch):
    def test_layout_and_round_trip(self):
        geometry = rdb.Geometry()
        total = (16 * GIB) // 512
        parts = rdb.layout(geometry, total, [
            ("DH0", 2 * GIB, rdb.DOSTYPE_FFS_INTL),
            ("DH1", None, rdb.DOSTYPE_PFS3),
        ])
        table = rdb.Rdb(geometry=geometry, partitions=parts,
                        cylinders=geometry.cylinders_for(total))
        buffer = io.BytesIO(table.to_bytes())
        back = rdb.Rdb.read(buffer)
        self.assertEqual([p.drive_name for p in back.partitions], ["DH0", "DH1"])
        self.assertEqual(back.partitions[0].dostype, rdb.DOSTYPE_FFS_INTL)
        self.assertEqual(back.partitions[1].dostype, rdb.DOSTYPE_PFS3)
        self.assertTrue(back.partitions[0].bootable)
        self.assertFalse(back.partitions[1].bootable)
        self.assertEqual(back.partitions[0].low_cyl, parts[0].low_cyl)
        self.assertEqual(back.partitions[1].high_cyl, parts[1].high_cyl)

    def test_partitions_do_not_overlap_or_leave_gaps(self):
        geometry = rdb.Geometry()
        total = (7 * GIB) // 512
        parts = rdb.layout(geometry, total, [
            ("DH0", 1 * GIB, rdb.DOSTYPE_FFS_INTL),
            ("DH1", 2 * GIB, rdb.DOSTYPE_PFS3),
            ("DH2", None, rdb.DOSTYPE_PFS3),
        ])
        for first, second in zip(parts, parts[1:]):
            self.assertEqual(second.low_cyl, first.high_cyl + 1)
        self.assertLessEqual(parts[-1].high_cyl, geometry.cylinders_for(total) - 1)

    def test_checksums_validate(self):
        table = rdb.Rdb(partitions=[rdb.Partition("DH0", 1, 100)], cylinders=200)
        data = table.to_bytes()
        for offset in (0, 512):
            block = data[offset:offset + 512]
            summed = struct.unpack_from(">I", block, 4)[0]
            total = sum(struct.unpack_from(">I", block, i * 4)[0]
                        for i in range(summed)) & 0xFFFFFFFF
            self.assertEqual(total, 0, f"block at {offset} has a bad checksum")

    def test_fshd_seglist_pointer_is_at_offset_72(self):
        """fhb_SegListBlocks, not fhb_Startup, points at the first LoadSegBlock.

        Getting this wrong is invisible to a round trip - reader and writer agree
        with each other - but produces an RDB whose file system handler AmigaOS
        can never find.  Verified against a real HstWB image.
        """
        table = rdb.Rdb(partitions=[rdb.Partition("DH0", 1, 100)], cylinders=200,
                        filesystems=[rdb.FileSystem(rdb.DOSTYPE_PDS3, b"HUNK" * 500)])
        data = table.to_bytes()
        fshd_block = next(i for i in range(16)
                          if data[i * 512:i * 512 + 4] == rdb.ID_FSHD)
        block = data[fshd_block * 512:(fshd_block + 1) * 512]
        self.assertEqual(struct.unpack_from(">i", block, 68)[0], 0,
                         "fhb_Startup must be zero")
        pointer = struct.unpack_from(">i", block, 72)[0]
        self.assertGreater(pointer, 0)
        self.assertEqual(data[pointer * 512:pointer * 512 + 4], rdb.ID_LSEG,
                         "fhb_SegListBlocks must point at an LSEG block")

    def test_dostype_parsing(self):
        self.assertEqual(rdb.parse_dostype("PFS3"), rdb.DOSTYPE_PFS3)
        self.assertEqual(rdb.parse_dostype("DOS\\3"), rdb.DOSTYPE_FFS_INTL)
        self.assertEqual(rdb.dostype_name(rdb.DOSTYPE_PFS3), "PFS3")

    def test_embedded_filesystem_round_trip(self):
        binary = os.urandom(5000)
        table = rdb.Rdb(partitions=[rdb.Partition("DH0", 1, 100)], cylinders=200,
                        filesystems=[rdb.FileSystem(rdb.DOSTYPE_PFS3, binary)])
        back = rdb.Rdb.read(io.BytesIO(table.to_bytes()))
        self.assertEqual(len(back.filesystems), 1)
        self.assertEqual(back.filesystems[0].dostype, rdb.DOSTYPE_PFS3)
        self.assertTrue(back.filesystems[0].seglist.startswith(binary))


class TestBootConfig(_Scratch):
    TEMPLATE = (
        "# sample\n"
        "kernel=Emu68-old\n"
        "total_mem=2048\n"
        "hdmi_group=2\n"
        "hdmi_mode=82\n"
        "#force_turbo=1\n"
        "#initramfs firmware.bin.gz,DiagROM\n"
        "initramfs kick.rom\n"
    )

    def test_untouched_keys_are_preserved(self):
        config = bootcfg.ConfigTxt(self.TEMPLATE)
        bootcfg.BootOptions(kernel="Emu68-new").apply_config(config)
        text = config.text()
        self.assertIn("total_mem=2048", text)
        self.assertIn("kernel=Emu68-new", text)
        self.assertNotIn("Emu68-old", text)

    def test_only_one_initramfs_line_stays_live(self):
        config = bootcfg.ConfigTxt(self.TEMPLATE)
        bootcfg.BootOptions(kickstart_file="kick31.rom").apply_config(config)
        live = [l for l in config.text().splitlines() if l.startswith("initramfs")]
        self.assertEqual(live, ["initramfs kick31.rom"])

    def test_automatic_hdmi_comments_the_mode_out(self):
        config = bootcfg.ConfigTxt(self.TEMPLATE)
        bootcfg.BootOptions(hdmi_automatic=True).apply_config(config)
        live = [l for l in config.text().splitlines()
                if l.startswith("hdmi_group") or l.startswith("hdmi_mode")]
        self.assertEqual(live, [])

    def test_no_kickstart_disables_maprom(self):
        config = bootcfg.ConfigTxt(self.TEMPLATE)
        bootcfg.BootOptions(kickstart_file=None).apply_config(config)
        live = [l for l in config.text().splitlines() if l.startswith("initramfs")]
        self.assertEqual(live, [])

    def test_the_ocs_timing_brakes_are_emitted(self):
        """Emu68's own parser takes chip_slowdown, dbf_slowdown and blitwait.

        A PiStorm runs the 68k far faster than any real Amiga, so OCS-era
        software that times itself against the hardware breaks on speed alone.
        These are the three brakes Emu68 offers for it.
        """
        options = bootcfg.BootOptions(chip_slowdown=True, dbf_slowdown=True,
                                      blitwait=True)
        parts = options.cmdline().split()
        self.assertIn("chip_slowdown", parts)
        self.assertIn("dbf_slowdown", parts)
        self.assertIn("blitwait", parts)

    def test_the_timing_brakes_are_off_unless_asked_for(self):
        parts = bootcfg.BootOptions().cmdline().split()
        for token in ("chip_slowdown", "dbf_slowdown", "blitwait"):
            self.assertNotIn(token, parts)

    def test_cmdline_generation(self):
        options = bootcfg.BootOptions(vc4_mem=64, vbr_move=True, sd_unit0_rw=True,
                                      extra_cmdline="sd.verbose=1")
        self.assertEqual(options.cmdline(),
                         "vc4.mem=64 vbr_move sd.unit0=rw sd.verbose=1")


def make_overlay(parameters: tuple[str, ...]) -> bytes:
    """A compiled device tree overlay that accepts ``parameters``.

    Enough of the flattened format for the reader to walk: a root node holding
    an ``__overrides__`` node whose properties are the parameter names, which
    is how a real overlay says what it answers to.
    """
    strings = bytearray()
    offsets = {}
    for name in parameters:
        offsets[name] = len(strings)
        strings += name.encode() + b"\0"

    body = bytearray()
    body += struct.pack(">I", 1) + b"\0\0\0\0"          # BEGIN_NODE ""
    body += struct.pack(">I", 1) + b"__overrides__\0\0\0"  # BEGIN_NODE
    for name in parameters:
        body += struct.pack(">III", 3, 4, offsets[name]) + b"\0\0\0\1"
    body += struct.pack(">I", 2)                           # END_NODE
    body += struct.pack(">I", 2)                           # END_NODE
    body += struct.pack(">I", 9)                           # END

    header_size = 40
    struct_off = header_size
    strings_off = struct_off + len(body)
    total = strings_off + len(strings)
    header = struct.pack(">IIIIIIIIII", 0xD00DFEED, total, struct_off,
                         strings_off, header_size, 17, 16, 0,
                         len(strings), len(body))
    return header + bytes(body) + bytes(strings)


class SettingsEmu68MovedIntoOverlays(unittest.TestCase):
    """Emu68 1.1 stopped reading four of the switches this tool writes.

    Its own ``overlays/overlays.md`` puts it plainly: "Starting with Emu68 1.1
    the use of cmdline.txt for adjusting Emu68 parameters is obsolete". Four
    went further than obsolete - ``unicam.boot``, ``unicam.smooth``,
    ``vbr_move``, ``z2_ram_size`` and ``sd.unit0`` are not in the 1.1 kernel at
    all, which was checked against the kernels themselves rather than the
    documentation. A card written the old way boots with the Framethrower
    unused, the Zorro II memory absent and the boot partition read-only, and
    nothing anywhere says so.

    Which form to write is decided by what the release ships, not by its
    version: a build can be made from a local zip or an unpacked folder that
    carries no version for anything to read.
    """

    MODERN = frozenset({"emu68", "unicam", "z2ram", "sdhc", "emmc", "noscsi",
                        "ntsc", "pal", "diagnostic"})

    def test_the_framethrower_is_asked_for_as_an_overlay(self):
        options = bootcfg.BootOptions(unicam=True, unicam_smooth=True)
        config = bootcfg.ConfigTxt("kernel=Emu68-pistorm.gz\n")
        options.apply_config(config, overlays=self.MODERN)
        self.assertIn("dtoverlay=unicam,boot,smooth", config.text())
        self.assertNotIn("unicam", options.cmdline(overlays=self.MODERN))

    def test_and_as_a_cmdline_switch_on_a_release_without_overlays(self):
        options = bootcfg.BootOptions(unicam=True, unicam_smooth=True)
        config = bootcfg.ConfigTxt("kernel=Emu68-pistorm\n")
        options.apply_config(config)
        self.assertNotIn("dtoverlay", config.text())
        self.assertIn("unicam.boot", options.cmdline())
        self.assertIn("unicam.smooth", options.cmdline())

    def test_framethrower_extras_are_carried_across_in_either_spelling(self):
        options = bootcfg.BootOptions(unicam=True,
                                      unicam_extra="unicam.sc=3 asp=1100")
        config = bootcfg.ConfigTxt("")
        options.apply_config(config, overlays=self.MODERN)
        self.assertIn("dtoverlay=unicam,boot,sc=3,asp=1100", config.text())

    def test_the_sd_overlay_follows_the_pi_that_is_fitted(self):
        #  Two drivers for the same job: brcm-sdhc on a Pi 3, brcm-emmc on a
        #  Pi 4 or CM4. Writing the wrong one leaves the partition read-only.
        options = bootcfg.BootOptions(sd_unit0_rw=True)
        for model, overlay in (("pi3", "sdhc"), ("pi4", "emmc"), ("cm4", "emmc")):
            with self.subTest(model):
                config = bootcfg.ConfigTxt("")
                options.apply_config(config, overlays=self.MODERN,
                                     sd_overlay=bootcfg.sd_overlay_for(model))
                self.assertIn(f"dtoverlay={overlay},unit0=rw", config.text())

    def test_with_no_pi_named_every_sd_overlay_is_written(self):
        #  An unanswered question must not silently drop the setting: one of
        #  the two is for the driver this board runs and the other is for a
        #  driver that is not there to read it.
        config = bootcfg.ConfigTxt("")
        bootcfg.BootOptions(sd_unit0_rw=True).apply_config(
            config, overlays=self.MODERN)
        self.assertIn("dtoverlay=sdhc,unit0=rw", config.text())
        self.assertIn("dtoverlay=emmc,unit0=rw", config.text())

    def test_zorro_two_memory_and_the_vector_base_move_too(self):
        options = bootcfg.BootOptions(z2_ram_size=8, vbr_move=True)
        config = bootcfg.ConfigTxt("")
        options.apply_config(config, overlays=self.MODERN)
        self.assertIn("dtoverlay=z2ram,size=8", config.text())
        self.assertIn("dtoverlay=emu68,vbr_move", config.text())

    def test_what_the_kernel_still_reads_stays_on_the_cmdline(self):
        """Moving a setting that works would be a risk with nothing to gain.

        These were checked against the 1.1 kernel and its sources: it still
        takes all of them from the bootargs the firmware hands it.
        """
        options = bootcfg.BootOptions(
            vc4_mem=64, limit_2g=True, swap_df0_with_df1=True,
            chip_slowdown=True, dbf_slowdown=True, blitwait=True,
            enable_slow_ram=True)
        line = options.cmdline(overlays=self.MODERN)
        for word in ("vc4.mem=64", "limit_2g", "swap_df0_with_df1",
                     "chip_slowdown", "dbf_slowdown", "blitwait",
                     "enable_c0_slow", "enable_c8_slow", "enable_d0_slow"):
            self.assertIn(word, line)

    def test_every_setting_that_moved_is_written_in_exactly_one_form(self):
        """The guard against the shape of bug that made this class necessary.

        A setting that moved has two halves that must stay together: the
        overlay line is written *and* the words that used to carry it are left
        out. Written in both forms, a card carries a switch its kernel does not
        read; written in neither, the setting is simply lost. The table is read
        here rather than the fields being listed again, so an entry added to it
        is covered by this without anybody remembering to come back.
        """
        fields = {f.name: f for f in dataclasses.fields(bootcfg.BootOptions)}
        for name, (_overlay, words) in bootcfg.MOVED_TO_OVERLAYS.items():
            with self.subTest(name):
                #  A value that turns the setting on, taken from the field's
                #  own type rather than from a list kept beside it.
                field = fields[name]
                value = True if field.type == "bool" else 8
                options = bootcfg.BootOptions(**{name: value})

                config = bootcfg.ConfigTxt("")
                options.apply_config(config, overlays=self.MODERN)
                written = config.text()
                self.assertIn("dtoverlay=", written,
                              f"{name} reached no overlay, so the setting is "
                              f"lost on Emu68 1.1")
                modern = options.cmdline(overlays=self.MODERN)
                for word in words:
                    self.assertNotIn(word, modern,
                                     f"{name} was written as {word}, which "
                                     f"this kernel does not read")

                #  And the other way round, on a release that has no overlays.
                old_config = bootcfg.ConfigTxt("")
                options.apply_config(old_config)
                self.assertNotIn("dtoverlay=", old_config.text())
                legacy = options.cmdline()
                self.assertTrue(any(word in legacy for word in words),
                                f"{name} reached neither the cmdline nor an "
                                f"overlay on a release that has no overlays")

    def test_the_aerial_cannot_be_captured_by_an_overlay_we_load(self):
        """``dtparam=`` belongs to the last overlay loaded, not to the file.

        So a ``dtparam=ant2`` left behind our own ``dtoverlay=`` line stops
        being the CM4's external aerial and becomes a parameter the unicam
        overlay has never heard of.
        """
        config = bootcfg.ConfigTxt("kernel=Emu68-pistorm.gz\n")
        options = bootcfg.BootOptions(cm4_external_antenna=True, unicam=True)
        options.apply_config(config, overlays=self.MODERN)
        lines = [l for l in config.text().splitlines() if l.startswith("dt")]
        aerial = lines.index("dtparam=ant2")
        self.assertEqual(lines[aerial - 1], "dtoverlay=",
                         "the aerial parameter is attached to whatever "
                         "overlay happens to precede it")


class AKernelFromSomewhereOtherThanTheRelease(unittest.TestCase):
    """Emu68's JIT has an unmerged change that makes driver transfers cheap.

    It is published as a kernel and nothing else - no firmware, no config.txt,
    no overlays - so it is not another release to choose instead. It is a
    kernel laid over an official release, which still supplies the rest of the
    boot partition.
    """

    def setUp(self):
        self.kernel = emu68.KERNELS_BY_KEY["rangeops"]

    def test_it_is_refused_where_it_cannot_be_used(self):
        for variant, tag, expected in (
                ("pistorm32lite", "v1.1.0-beta.1", True),
                ("pistorm", "v1.1.0-beta.1", True),
                #  No build of it for a bare Raspberry Pi.
                ("raspi", "v1.1.0-beta.1", False),
                #  Built against 1.1; the older releases cannot carry it.
                ("pistorm32lite", "v1.0.7", False)):
            with self.subTest(f"{variant} {tag}"):
                self.assertEqual(emu68.kernel_suits(self.kernel, variant, tag),
                                 expected)

    def test_an_unreadable_version_is_allowed_through(self):
        #  A local zip or an unpacked folder carries no tag for anything to
        #  read, and refusing what cannot be checked would hide it from
        #  everybody building that way.
        self.assertTrue(emu68.kernel_suits(self.kernel, "pistorm32lite", ""))

    def test_the_version_is_read_out_of_the_kernel_itself(self):
        """A kernel is chosen by name, and a name proves nothing."""
        import gzip                                          # noqa: PLC0415
        path = Path(tempfile.mkdtemp()) / "Emu68-pistorm.gz"
        path.write_bytes(gzip.compress(
            b"\x00\x00$VER: Emu68 1.1.0-alpha.2 (28.07.2026) git:e23e328\x00"))
        self.assertEqual(emu68.kernel_version(path),
                         "Emu68 1.1.0-alpha.2 (28.07.2026) git:e23e328")

    def test_a_file_with_no_version_in_it_says_so_rather_than_guessing(self):
        path = Path(tempfile.mkdtemp()) / "Emu68-pistorm.gz"
        path.write_bytes(b"not a kernel at all")
        self.assertEqual(emu68.kernel_version(path), "")

    def test_it_keeps_the_name_the_release_gave_the_kernel(self):
        """``kernel=`` in config.txt names a file, and that file has to be
        the one that is there."""
        folder = Path(tempfile.mkdtemp())
        official = folder / "Emu68-pistorm.gz"
        official.write_bytes(b"the official kernel")
        other = folder / "config.txt"
        other.write_bytes(b"kernel=Emu68-pistorm.gz\n")

        def asset(_kernel, _variant):
            return ("https://example/Emu68-something-else.gz", 4)

        def download(_url, destination, _size, _progress):
            destination.write_bytes(b"the forked kernel")
            return destination

        with unittest.mock.patch.object(emu68, "kernel_asset", asset), \
                unittest.mock.patch.object(emu68, "download", download):
            files = emu68.install_kernel(self.kernel, "pistorm32lite",
                                         [official, other], folder, QUIET)
        self.assertEqual(official.read_bytes(), b"the forked kernel")
        self.assertIn(official, files)
        self.assertFalse((folder / "Emu68-something-else.gz").exists())

    def test_the_build_refuses_a_board_it_has_no_kernel_for(self):
        #  Substituting another board's kernel produces a card that does not
        #  boot at all, so this stops rather than carrying on.
        config = builder.BuildConfig(kernel_key="rangeops", variant="raspi")
        with self.assertRaises(RuntimeError) as caught:
            builder._install_chosen_kernel(config, [], Path("/nowhere"), QUIET)
        self.assertIn("no build for", str(caught.exception))

    def test_the_drivers_follow_the_kernel_and_nothing_else_does(self):
        """Drivers built against the extensions only run on a kernel that has
        them, and their own installer refuses any other."""
        from pistorm_imager.core import packages               # noqa: PLC0415
        self.assertEqual(
            builder.BuildConfig(kernel_key="rangeops").driver_flavour(),
            "rangeops")
        self.assertEqual(builder.BuildConfig().driver_flavour(), "")

        stack = packages.CATALOGUE_BY_KEY["genet"]
        self.assertTrue(stack.archive(None, "rangeops").path.endswith(
            "-rangeops.lha"))
        self.assertFalse(stack.archive().path.endswith("-rangeops.lha"))
        #  And a package that has nothing to do with the Raspberry Pi is
        #  fetched from exactly where it always was.
        aminet = packages.CATALOGUE_BY_KEY["lha"]
        self.assertEqual(aminet.archive(None, "rangeops").path,
                         aminet.archive().path)


class SettingsThatOnlyEmu68OneOneHas(unittest.TestCase):
    """Three settings that arrived with the overlays and have no older form.

    Unlike the settings that *moved*, there is nothing to fall back on here:
    an older Emu68 cannot be told about them at all. So the build says what it
    could not honour, rather than writing nothing and leaving the setting
    looking as though it took - which is the complaint this whole area of the
    code was built around.
    """

    MODERN = frozenset({"emu68", "unicam", "z2ram", "sdhc", "emmc", "noscsi",
                        "ntsc", "pal", "diagnostic"})

    def written(self, **settings) -> str:
        config = bootcfg.ConfigTxt("")
        bootcfg.BootOptions(**settings).apply_config(config,
                                                     overlays=self.MODERN)
        return config.text()

    def test_the_ide_check_can_be_skipped(self):
        self.assertIn("dtoverlay=noscsi", self.written(no_ide=True))

    def test_the_video_standard_can_be_stated(self):
        self.assertIn("dtoverlay=pal", self.written(video_standard="pal"))
        self.assertIn("dtoverlay=ntsc", self.written(video_standard="ntsc"))
        #  And is left alone when nobody said, which is the usual answer.
        self.assertNotIn("dtoverlay=", self.written(video_standard=""))

    def test_a_video_standard_nobody_recognises_is_not_written(self):
        self.assertNotIn("dtoverlay=", self.written(video_standard="secam"))

    def test_the_jit_cache_size_can_be_set(self):
        self.assertIn("dtoverlay=emu68,m68k_jit_size=32",
                      self.written(jit_cache_mb=32))

    def test_two_settings_on_one_overlay_share_a_line(self):
        """A second ``dtoverlay=emu68`` replaces the first rather than adding
        to it, so a card asked for both would have come out with one."""
        written = self.written(jit_cache_mb=32, vbr_move=True)
        lines = [l for l in written.splitlines() if l.startswith("dtoverlay=emu68")]
        self.assertEqual(len(lines), 1, written)
        self.assertIn("vbr_move", lines[0])
        self.assertIn("m68k_jit_size=32", lines[0])

    def test_an_older_release_is_told_what_it_cannot_honour(self):
        options = bootcfg.BootOptions(no_ide=True, video_standard="ntsc",
                                      jit_cache_mb=32)
        said = options.unsupported(frozenset())
        self.assertEqual(len(said), 3, said)
        self.assertEqual(options.unsupported(self.MODERN), [])
        #  And nothing is written into the cmdline in their place: there is no
        #  spelling for them there, and inventing one would be a card carrying
        #  a switch its kernel has never heard of.
        self.assertEqual(options.cmdline(), "")


class ReadingAnOverlaysOwnParameterNames(unittest.TestCase):
    """A parameter spelled wrongly does nothing and says nothing about it.

    Which is how ``enable_c0_slow`` went missing from every card this tool
    wrote. An overlay lists the names it answers to inside itself, so the
    spelling can be checked against the file that has to honour it.
    """

    def test_the_names_are_read_out_of_the_file(self):
        blob = make_overlay(("boot", "smooth", "sc", "type"))
        path = Path(tempfile.mkdtemp()) / "unicam.dtbo"
        path.write_bytes(blob)
        self.assertEqual(emu68.overlay_parameters(path),
                         frozenset({"boot", "smooth", "sc", "type"}))
        self.assertNotIn("smoothe", emu68.overlay_parameters(path))

    def test_a_file_that_is_not_an_overlay_answers_nothing_rather_than_wrongly(self):
        path = Path(tempfile.mkdtemp()) / "not-an-overlay.dtbo"
        path.write_bytes(b"this is not a device tree")
        self.assertEqual(emu68.overlay_parameters(path), frozenset())

    def test_a_release_is_asked_what_overlays_it_ships(self):
        files = [Path("overlays/unicam.dtbo"), Path("overlays/z2ram.dtbo"),
                 Path("Emu68-pistorm.gz"), Path("config.txt")]
        self.assertEqual(emu68.overlays_in(files), frozenset({"unicam", "z2ram"}))
        self.assertEqual(emu68.overlays_in([Path("Emu68-pistorm")]), frozenset())

    def test_and_the_file_behind_a_name_can_be_found_again(self):
        files = [Path("overlays/unicam.dtbo"), Path("overlays/z2ram.dtbo")]
        self.assertEqual(emu68.overlay_path(files, "z2ram"),
                         Path("overlays/z2ram.dtbo"))
        self.assertIsNone(emu68.overlay_path(files, "emmc"))


class TestKickstart(_Scratch):
    @staticmethod
    def rom(version=40, revision=68) -> bytes:
        data = bytearray(512 * 1024)
        data[0:4] = b"\x11\x11\x4e\xf9"
        struct.pack_into(">HH", data, 12, version, revision)
        return bytes(data)

    def test_identifies_a1200_rom(self):
        path = self.scratch() / "kick.rom"
        path.write_bytes(self.rom())
        info = kickstart.identify(path)
        self.assertTrue(info.aga)
        self.assertTrue(info.usable)
        self.assertIn("3.1", info.name)

    def test_flags_non_aga_rom(self):
        path = self.scratch() / "kick.rom"
        path.write_bytes(self.rom(40, 63))
        self.assertFalse(kickstart.identify(path).aga)

    def test_byte_swapped_rom_is_corrected(self):
        original = self.rom()
        swapped = bytearray(original)
        swapped[0::2], swapped[1::2] = original[1::2], original[0::2]
        path = self.scratch() / "kick.rom"
        path.write_bytes(bytes(swapped))
        info = kickstart.identify(path)
        self.assertTrue(info.byte_swapped)
        self.assertEqual(kickstart.prepare(info), original)

    def test_cloanto_rom_needs_its_key(self):
        folder = self.scratch()
        key = b"\x11\x22\x33\x44\x55"
        plain = self.rom()
        encrypted = bytes(b ^ key[i % len(key)] for i, b in enumerate(plain))
        (folder / "kick.rom").write_bytes(b"AMIROMTYPE1" + encrypted)
        info = kickstart.identify(folder / "kick.rom")
        self.assertTrue(info.encrypted)
        self.assertFalse(info.usable)          # no key yet
        (folder / "rom.key").write_bytes(key)
        info = kickstart.identify(folder / "kick.rom")
        self.assertTrue(info.usable)
        self.assertEqual(kickstart.prepare(info), plain)

    def test_the_wrong_key_is_said_to_be_the_wrong_key(self):
        #  Decrypting with another set's rom.key gives noise, which was
        #  reported as "Not a Kickstart ROM" - true of the noise, and no
        #  help to anybody holding a perfectly good ROM.
        folder = self.scratch()
        key = b"\x11\x22\x33\x44\x55"
        plain = self.rom()
        encrypted = bytes(b ^ key[i % len(key)] for i, b in enumerate(plain))
        (folder / "kick.rom").write_bytes(b"AMIROMTYPE1" + encrypted)
        (folder / "rom.key").write_bytes(b"\x99" * 7)
        info = kickstart.identify(folder / "kick.rom")
        self.assertFalse(info.usable)
        self.assertNotIn("Not a Kickstart", info.name)
        self.assertIn("rom.key", info.name)

    def test_a_release_built_for_every_model_is_not_called_the_a1200s(self):
        #  From 3.1.4 one version.revision is built for each machine; 47.96
        #  was labelled A1200 and its A500 build offered as the AGA ROM.
        folder = self.scratch()
        unnamed = folder / "kick.rom"
        unnamed.write_bytes(self.rom(47, 96))
        info = kickstart.identify(unnamed)
        self.assertNotIn("A1200", info.name)
        self.assertIsNone(info.aga, "nothing says which machine it is for")
        for name, aga, model in (("kicka500.rom", False, "A500"),
                                 ("kicka1200.rom", True, "A1200"),
                                 ("kickCDTVa1000a500a2000a600.rom", False,
                                  "A500")):
            with self.subTest(name):
                path = folder / name
                path.write_bytes(self.rom(47, 96))
                info = kickstart.identify(path)
                self.assertIs(info.aga, aga)
                self.assertIn(model, info.name)

    def test_a_known_build_is_known_by_its_contents_whatever_its_name(self):
        plain = self.rom(47, 96)
        digest = hashlib.sha1(plain).hexdigest()
        path = self.scratch() / "kicka1200.rom"        # a misleading name
        path.write_bytes(plain)
        with unittest.mock.patch.dict(kickstart.ROM_MODELS,
                                      {digest: ("A500",)}):
            info = kickstart.identify(path)
        self.assertIs(info.aga, False)
        self.assertIn("A500", info.name)


def checksummed(size: int, seed: int, version=34, revision=5) -> bytes:
    """A ROM image whose own checksum adds up, as exec checks it."""
    data = bytearray(hashlib.sha256(bytes([seed])).digest() * (size // 32))
    data[0:4] = b"\x11\x11\x4e\xf9"
    struct.pack_into(">HH", data, 12, version, revision)
    struct.pack_into(">I", data, size - 24, 0)
    total = 0
    for (word,) in struct.iter_unpack(">I", bytes(data)):
        total += word
        if total > 0xFFFFFFFF:
            total = (total & 0xFFFFFFFF) + 1
    struct.pack_into(">I", data, size - 24, ~total & 0xFFFFFFFF)
    return bytes(data)


class KickstartsForWHDLoad(_Scratch):
    """WHDLoad's own tables say which ROMs it can use, and what to call them.

    Each .RTB begins with the checksum its ROM carries; a ROM in the chosen
    folder that carries one of them goes into Devs/Kickstarts under the
    table's name. Asked for as "select a folder for whdload kickstarts -
    recognise them, copy and rename into the appropriate dir".
    """

    def tables(self, *roms: tuple[str, bytes]) -> Path:
        folder = self.scratch() / "Kickstarts"
        folder.mkdir()
        for name, data in roms:
            checksum = kickstart.stored_checksum(data)
            (folder / f"{name}.RTB").write_bytes(
                struct.pack(">I", checksum) + bytes(16))
        return folder

    def test_the_checksum_a_rom_carries(self):
        rom = checksummed(256 * 1024, 1)
        self.assertIsNotNone(kickstart.stored_checksum(rom))
        damaged = bytearray(rom)
        damaged[100] ^= 1
        self.assertIsNone(kickstart.stored_checksum(bytes(damaged)),
                          "a patched or damaged ROM is not the one a table "
                          "is for")

    def test_roms_are_recognised_and_named_by_the_tables(self):
        one_three = checksummed(256 * 1024, 1)
        three_oh = checksummed(512 * 1024, 2, 39, 106)
        stranger = checksummed(512 * 1024, 3, 47, 96)
        tables = kickstart.relocation_tables([self.tables(
            ("kick34005.A500", one_three), ("kick39106.A1200", three_oh))])
        roms = self.scratch()
        #  Kept doubled to 512K, as 256K ROMs often are, and encrypted.
        (roms / "Kickstart 1.3.rom").write_bytes(one_three * 2)
        key = b"\x42\x17\x99"
        (roms / "kick30.rom").write_bytes(b"AMIROMTYPE1" + bytes(
            b ^ key[i % len(key)] for i, b in enumerate(three_oh)))
        (roms / "rom.key").write_bytes(key)
        (roms / "kick32.rom").write_bytes(stranger)
        found = {name: data for name, data, _info
                 in kickstart.whdload_images(roms, tables)}
        self.assertEqual(found, {"kick34005.A500": one_three,
                                 "kick39106.A1200": three_oh})

    def test_the_build_takes_the_chosen_folder_over_the_kickstarts_own(self):
        rom = checksummed(256 * 1024, 1)
        drawer = self.tables(("kick34005.A500", rom))
        boot_rom_folder, chosen = self.scratch(), self.scratch()
        (boot_rom_folder / "kick.rom").write_bytes(checksummed(
            512 * 1024, 4, 40, 68))
        (chosen / "a500.rom").write_bytes(rom)
        package = next(p for p in builder.packages.CATALOGUE
                       if p.kickstart_drawer)
        resolved = [(str(drawer), package.kickstart_drawer)]
        config = builder.BuildConfig(
            kickstart_path=str(boot_rom_folder / "kick.rom"))
        self.assertEqual(builder._kickstart_images(config, package, QUIET,
                                                   resolved), [],
                         "the Kickstart's own folder has no 1.3")
        config.whdload_kickstarts = str(chosen)
        placed = builder._kickstart_images(config, package, QUIET, resolved)
        self.assertEqual([(Path(s).name, d) for s, d in placed],
                         [("kick34005.A500", package.kickstart_drawer)])
        self.assertEqual(Path(placed[0][0]).read_bytes(), rom)

    def test_a_folder_that_is_not_there_is_refused(self):
        wanting = next(p.key for p in builder.packages.CATALOGUE
                       if p.kickstart_drawer)
        config = builder.BuildConfig(target="/tmp/x.img",
                                     whdload_kickstarts="/nonexistent/roms")
        self.assertFalse([p for p in config.validate() if "WHDLoad" in p],
                         "not asked of a card WHDLoad is not going on")
        config.package_keys = [wanting]
        self.assertTrue([p for p in config.validate() if "WHDLoad" in p])


class InputsRootCannotRead(_Scratch):
    """A card is written by root, and root cannot read a network share.

    A Kickstart folder on a NAS opened from the file manager stopped the
    build with "Permission denied": gvfs, like any FUSE mount without
    allow_other, refuses root whatever the file's permissions say. What is
    on one is copied, as the user, to where root can read it.
    """

    MOUNTINFO = (
        "36 25 0:31 / /run/user/1000/gvfs rw,nosuid,nodev - fuse.gvfsd-fuse "
        "gvfsd-fuse rw,user_id=1000,group_id=1000\n"
        "37 25 0:32 / /mnt/shared\\040disk rw - fuse.sshfs host: "
        "rw,allow_other\n"
        "38 25 0:33 / /sys/fs/fuse/connections rw - fusectl fusectl rw\n"
        "39 25 8:1 / / rw - ext4 /dev/sda1 rw\n")

    def test_the_mounts_only_the_user_can_read(self):
        from pistorm_imager.core import prepare             # noqa: PLC0415
        info = self.scratch() / "mountinfo"
        info.write_text(self.MOUNTINFO)
        self.assertEqual(prepare.user_only_mounts(info),
                         [Path("/run/user/1000/gvfs")],
                         "allow_other, fusectl and ordinary disks are fine")

    def test_what_is_on_one_is_copied_and_pointed_at(self):
        from pistorm_imager.core import prepare             # noqa: PLC0415
        share, into = self.scratch(), self.scratch()
        roms = share / "Firmware"
        roms.mkdir()
        (roms / "kick13.rom").write_bytes(checksummed(256 * 1024, 1))
        (roms / "kick31.rom").write_bytes(checksummed(512 * 1024, 2, 40, 68))
        (roms / "notes.txt").write_text("not a ROM")
        games = share / "Games"
        (games / "WHDLoad").mkdir(parents=True)
        (games / "WHDLoad" / "Game.slave").write_bytes(b"slave")
        wanting = next(p.key for p in builder.packages.CATALOGUE
                       if p.kickstart_drawer)
        config = builder.BuildConfig(
            kickstart_path=str(roms / "kick31.rom"), package_keys=[wanting],
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH1", None, "PFS3", False, 0, content_folder=str(games))])
        staged = prepare.stage_user_only_inputs(config, into, QUIET,
                                                mounts=[share])
        for path in (staged.kickstart_path, staged.whdload_kickstarts,
                     staged.amiga_partitions[0].content_folder):
            self.assertTrue(Path(path).is_relative_to(into), path)
        self.assertEqual(Path(staged.kickstart_path).read_bytes(),
                         (roms / "kick31.rom").read_bytes())
        self.assertEqual(sorted(p.name for p in
                                Path(staged.whdload_kickstarts).iterdir()),
                         ["kick13.rom", "kick31.rom"],
                         "the ROMs in the folder, not the whole folder")
        self.assertTrue((Path(staged.amiga_partitions[0].content_folder)
                         / "WHDLoad" / "Game.slave").is_file())

    def test_nothing_moves_when_nothing_needs_to(self):
        from pistorm_imager.core import prepare             # noqa: PLC0415
        config = builder.BuildConfig(kickstart_path="/home/me/kick.rom")
        self.assertEqual(prepare.stage_user_only_inputs(
            config, self.scratch(), QUIET, mounts=[]), config)
        #  Off the share, the WHDLoad folder keeps following the Kickstart.
        staged = prepare.stage_user_only_inputs(
            config, self.scratch(), QUIET, mounts=[Path("/run/user/1000/gvfs")])
        self.assertEqual(staged, config)


class WaitingForEmu68(_Scratch):
    """The block a PiStorm's IDE drive starts with, and where it goes."""

    def test_it_goes_after_the_heading_and_before_anything_run(self):
        staged = self.scratch()
        (staged / "S").mkdir()
        (staged / "S" / "Startup-Sequence").write_bytes(
            b"; $VER: Startup-Sequence 47.14\n; for hard drives\n\n"
            b"Version exec.library version 47 >NIL:\nSetPatch\n")
        self.assertTrue(builder.wait_for_emu68(staged, 47))
        text = (staged / "S" / "Startup-Sequence").read_text(encoding="latin-1")
        self.assertTrue(text.startswith("; $VER: Startup-Sequence 47.14\n"
                                         "; for hard drives\n"))
        self.assertLess(text.index("Version >NIL: exec.library 47"),
                        text.index("SetPatch"))
        #  Not a counted loop: T:, which a backtick needs, is not there yet.
        self.assertNotIn("`", text)
        builder.wait_for_emu68(staged, 47)
        self.assertEqual(text, (staged / "S" / "Startup-Sequence")
                         .read_text(encoding="latin-1"), "only once")

    def test_without_a_startup_sequence_nothing_is_made(self):
        self.assertFalse(builder.wait_for_emu68(self.scratch(), 47))


class ADriveForTheIdePort(_Scratch):
    """How far into a drive on an A600's or A1200's own IDE port is reached.

    Proved in FS-UAE through its IDE controller: on a 3.1 ROM, a PFS3 drive
    past the first 4 GB is uninitialised until AmigaOS 3.2's scsi.device is
    loaded, and a 20 GB DH0 cannot even be started to load it.
    """

    def drive(self, sizes=(20 * GIB, 18 * GIB, None), machine="a600",
              accelerator="accelerator", **given) -> builder.BuildConfig:
        return builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target="/tmp/cf.img",
            image_size=64 * GIB, amiga_only=True, install_emu68=False,
            machine_key=machine, accelerator=accelerator,
            accelerator_cpu="68020",
            amiga_partitions=[
                builder.AmigaPartitionSpec(f"DH{n}", size, "PFS3", n == 0,
                                           0 if n == 0 else -128)
                for n, size in enumerate(sizes)], **given)

    @staticmethod
    def about_reach(config) -> list[str]:
        return [p for p in config.validate() if "4 GB" in p]

    def test_the_drives_past_4gb_are_found_where_the_build_puts_them(self):
        reach = builder.ide_reach(self.drive(), None)
        self.assertEqual(reach.beyond, ("DH0", "DH1", "DH2"))
        self.assertEqual(reach.boot, "DH0")
        self.assertGreater(reach.boot_end, 20 * GIB)
        self.assertEqual(reach.driver, "Devs/A600/scsi.device")
        small = builder.ide_reach(self.drive((1 * GIB, 2 * GIB, None)), None,
                                  16 * GIB)
        self.assertEqual(small.beyond, ("DH2",))

    def test_a_boot_drive_the_old_kickstart_cannot_read_is_refused(self):
        #  With the driver to hand, so the boot drive is the only problem -
        #  and so the answer does not depend on this computer's samples.
        with self.with_drivers({"A600": Path("/x/A600/scsi.device")}):
            problems = self.about_reach(self.drive())
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("DH0", problems[0])
        self.assertIn("first 4 GB", problems[0])

    def with_drivers(self, found):
        from pistorm_imager.core import presets          # noqa: PLC0415
        return unittest.mock.patch.object(presets, "find_ide_drivers",
                                          return_value=found)

    def test_without_the_driver_anywhere_it_is_refused(self):
        config = self.drive((1 * GIB, None), install_amigaos=True,
                            adf_folder=str(self.scratch()))
        with self.with_drivers({}):
            problems = self.about_reach(config)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("samples/drivers/A600", problems[0])
        self.assertIn("DH1", problems[0])

    def test_with_the_driver_in_samples_any_system_can_have_it(self):
        config = self.drive((1 * GIB, None), install_amigaos=True,
                            adf_folder=str(self.scratch()))
        with self.with_drivers({"A600": Path("/x/A600/scsi.device")}):
            self.assertEqual(self.about_reach(config), [])

    def test_the_build_gives_the_drive_every_models_copy_and_loadmodule(self):
        config = self.drive((1 * GIB, None))
        found = {"A600": Path("/x/A600/scsi.device"),
                 "A1200": Path("/x/A1200/scsi.device")}
        with self.with_drivers(found):
            given = builder._bring_ide_driver(config, self.scratch(),
                                              Progress(), 64 * GIB)
        boot = given.amiga_partitions[0]
        self.assertIn(("/x/A600/scsi.device", "Devs/A600"), boot.overlays)
        self.assertIn(("/x/A1200/scsi.device", "Devs/A1200"), boot.overlays)
        loaders = [p.key for p in packages.CATALOGUE if p.loads_modules]
        self.assertTrue(loaders)
        self.assertTrue(set(loaders) <= set(given.package_keys))
        #  And the boot script runs it.
        editor = builder._startup_sequence_editor(given, Progress())
        self.assertIn("      C:LoadModule AUTO", editor.lines)

    def test_loadmodule_names_no_module_whatever_it_is_for(self):
        """On a 3.2 ROM LoadModule found modules already resident and failed,
        and a failed command ends the Startup-Sequence at a Shell prompt: so
        it runs only below 3.1.4, which is all it is for, and cannot fail."""
        for keys in (["iconlib"], ["loadmodule"], ["iconlib", "loadmodule"]):
            editor = builder._startup_sequence_editor(
                builder.BuildConfig(package_keys=keys), Progress())
            self.assertEqual(editor.lines, [
                f"Version >NIL: exec.library {builder.LARGE_DRIVE_KICKSTART}",
                "IF WARN",
                "   IF EXISTS C:LoadModule",
                "      FailAt 21",
                "      C:LoadModule AUTO",
                "      FailAt 10",
                "   EndIF",
                "EndIF"], keys)
        self.assertIsNone(builder._startup_sequence_editor(
            builder.BuildConfig(package_keys=["lha"]), Progress()))

    def test_a_release_that_loads_its_own_modules_is_left_to_it(self):
        """3.2's ROM update brings them; loading more over it on a 3.1 ROM
        crashed the machine with 8000 0006 after the update's restart."""
        def editor(release):
            return builder._startup_sequence_editor(builder.BuildConfig(
                package_keys=["iconlib", "loadmodule"], os_cd="/x/os.iso",
                os_cd_release=release), Progress())
        self.assertIsNone(editor("3.2"))
        self.assertIsNotNone(editor("3.9"))

    def test_a_drive_that_brings_its_own_driver_is_left_alone(self):
        staged = self.scratch()
        (staged / "Devs" / "A600").mkdir(parents=True)
        (staged / "Devs" / "A600" / "scsi.device").write_bytes(b"3.2's")
        config = self.drive((1 * GIB, None))
        config.amiga_partitions[0].content_folder = str(staged)
        with self.with_drivers({}):
            self.assertIs(builder._bring_ide_driver(
                config, self.scratch(), Progress(), 64 * GIB), config)

    def test_a_drive_within_4gb_is_given_nothing(self):
        config = self.drive((1 * GIB, None))
        self.assertIs(builder._bring_ide_driver(
            config, self.scratch(), Progress(), 4 * GIB), config)

    def test_a_cd_install_is_judged_by_what_it_stages(self):
        disc = self.scratch() / "os.iso"
        disc.write_bytes(b"")
        self.assertEqual(self.about_reach(
            self.drive((1 * GIB, None), os_cd=str(disc))), [])

    def test_a_kickstart_that_reaches_needs_no_driver(self):
        machine = machines.MACHINES_BY_KEY["a1200"]
        for version, needed in ((40, True), (45, True), (46, False),
                                (47, False)):
            reach = builder.IdeReach(machine, ("DH1",), "DH0", 20 * GIB,
                                     version)
            self.assertEqual(reach.needs_driver, needed, version)
            self.assertEqual(bool(reach.problems(False)), needed, version)

    def test_a_drive_carrying_the_driver_with_a_small_boot_is_fine(self):
        reach = builder.ide_reach(self.drive((1 * GIB, None)), None)
        self.assertEqual(reach.problems(True), [])
        self.assertIn(reach.driver, reach.summary())

    def test_behind_a_pistorm_emu68s_kickstart_decides(self):
        rom = self.scratch() / "kick.rom"
        rom.write_bytes(b"")
        config = self.drive(machine="a1200", accelerator="pistorm",
                            kickstart_path=str(rom))
        for version, refused in ((47, False), (40, True)):
            with unittest.mock.patch.object(
                    builder.kickstart, "identify",
                    return_value=unittest.mock.Mock(version=version)):
                self.assertEqual(bool(self.about_reach(config)), refused,
                                 version)
        #  None chosen: Emu68 runs the disc's own, which the build finds.
        self.assertEqual(self.about_reach(dataclasses.replace(
            config, kickstart_path="")), [])

    def test_within_the_first_4gb_nothing_is_needed(self):
        reach = builder.ide_reach(self.drive((1 * GIB, None)), None, 4 * GIB)
        self.assertEqual(reach.beyond, ())
        self.assertFalse(reach.needs_driver)
        self.assertIn("within the first 4 GB", reach.summary())

    def test_only_a_drive_for_the_amigas_own_ide_port(self):
        self.assertIsNone(builder.ide_reach(self.drive(machine="a500"), None))
        self.assertIsNone(builder.ide_reach(
            dataclasses.replace(self.drive(), amiga_only=False), None))
        self.assertEqual(
            [m.key for m in machines.MACHINES if m.ide_port],
            ["a600", "a1200"])


class FindingTheIdeDriver(_Scratch):
    """The driver comes from the user's own AmigaOS, laid out by model."""

    def driver(self, version: str = "47.4") -> bytes:
        return (b"\x00\x00\x03\xf3" + b"\0" * 20
                + f"IDE_scsidisk {version} (30.12.2019)".encode() + b"\0")

    def find(self, layout: dict[str, bytes]) -> dict:
        from pistorm_imager.core import presets          # noqa: PLC0415
        root, cache = self.scratch(), self.scratch()
        for relative, data in layout.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(data)
        with unittest.mock.patch.object(presets, "_search_roots",
                                        return_value=[root]), \
                unittest.mock.patch.object(presets.emu68, "cache_dir",
                                           return_value=cache):
            found = presets.find_ide_drivers()
            again = presets.find_ide_drivers()
        self.assertEqual(found, again, "kept, and found again in the cache")
        for path in found.values():
            self.assertTrue(path.is_relative_to(cache))
        return found

    def test_found_in_the_drawer_named_for_its_model(self):
        found = self.find({"drivers/A1200/scsi.device": self.driver(),
                           "drivers/A600/scsi.device": self.driver()})
        self.assertEqual(sorted(found), ["A1200", "A600"])

    def test_a_driver_that_does_not_say_its_model_is_not_guessed_at(self):
        self.assertEqual(self.find({"drivers/scsi.device": self.driver(),
                                    "A3000/scsi.device": self.driver()}), {})

    def test_one_that_cannot_reach_past_4gb_is_not_taken(self):
        """3.1's own is version 40; 3.1.4 is where the reach came in."""
        self.assertEqual(self.find(
            {"drivers/A1200/scsi.device": self.driver("40.12")}), {})

    def test_something_else_by_that_name_is_not_taken(self):
        self.assertEqual(self.find(
            {"drivers/A1200/scsi.device": b"not a program"}), {})


class AnArchiveWithOneBadFile(unittest.TestCase):
    """A member that fails its checksum is not the whole archive."""

    def test_only_checksum_failures_are_tolerated(self):
        self.assertEqual(packages._damaged_members(
            "ERROR: Data Error : LoadModule/ExtractModule\n"
            "Sub items Errors: 1\n"), ["LoadModule/ExtractModule"])
        self.assertEqual(packages._damaged_members(
            "ERROR: CRC Failed : a/b\nERROR: Data Error : c\n"), ["a/b", "c"])

    def test_anything_else_still_fails(self):
        self.assertEqual(packages._damaged_members(
            "ERROR: Data Error : a\nERROR: Unexpected end of archive\n"), [])
        self.assertEqual(packages._damaged_members(
            "ERROR: Can not open the file as archive\n"), [])


class ChoosingWhereSoftwareIsKept(unittest.TestCase):
    """Each kind of software on one drive, and a drive that can hold it."""

    def config(self, *drives) -> builder.BuildConfig:
        return builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target="/tmp/x.img",
            amiga_partitions=[
                builder.AmigaPartitionSpec("DH0", 1 * GIB, "PFS3", True, 0),
                *drives])

    @staticmethod
    def about_software(config) -> list[str]:
        return [p for p in config._software_problems()]

    def test_each_kind_goes_to_the_drive_chosen_for_it(self):
        config = self.config(
            builder.AmigaPartitionSpec("DH1", 1 * GIB, "PFS3",
                                       software=["Internet", "Tools"]),
            builder.AmigaPartitionSpec("DH2", None, "PFS3",
                                       software=["Games"]))
        self.assertEqual(builder.software_homes(config),
                         {"Internet": "DH1", "Tools": "DH1",
                          "Games": "DH2"})
        self.assertEqual(self.about_software(config), [])

    def test_a_package_and_what_shares_its_drawer_stay_together(self):
        """AGS2 is Games and its pictures are System; both fill
        Programs/AGS2. Split, the menu program went to the Games drive and
        its icon stayed on System, and double clicking it started nothing."""
        pairs = [("x/AGS2", "Programs/AGS2"), ("x/AGS2menu", "Programs/AGS2"),
                 ("x/Background.iff", "Programs/AGS2"),
                 ("x/Game Selector.info", "Programs/AGS2"),
                 ("x/MUI", "System/MUI")]
        credit = {pairs[0]: "ags2", pairs[1]: "ags2", pairs[2]: "ags2_screens",
                  pairs[3]: "ags2_screens", pairs[4]: "mui"}
        home = builder._homes_by_package(pairs, credit, {"Games": "DH1"})
        self.assertEqual(home["ags2"], "DH1")
        self.assertEqual(home["ags2_screens"], "DH1")
        self.assertIsNone(home["mui"], "MUI shares no drawer with AGS2")

    def test_a_drawer_two_packages_fill_moves_whole(self):
        """So "Assign AGS: SYS:Programs/AGS2" follows it to its drive."""
        pairs = [("x/AGS2", "Programs/AGS2"), ("x/pic.iff", "Programs/AGS2")]
        credit = {pairs[0]: "ags2", pairs[1]: "ags2_screens"}
        away = {pair: "DH1" for pair in pairs}
        with unittest.mock.patch.object(builder, "_lands_at",
                                        lambda pair: [f"{pair[1]}/{Path(pair[0]).name}"]):
            whole = builder._drawers_moved_whole(pairs, away, credit)
        self.assertEqual(whole.get("Programs/AGS2"), "DH1")
        self.assertEqual(
            compat.repath("Assign >NIL: AGS: SYS:Programs/AGS2\n", whole),
            "Assign >NIL: AGS: DH1:Programs/AGS2\n")

    def test_the_boot_drive_keeps_what_no_other_is_given(self):
        config = self.config()
        config.amiga_partitions[0].software = ["Internet"]
        self.assertEqual(builder.software_homes(config), {})

    def test_one_kind_on_two_drives_is_refused(self):
        problems = self.about_software(self.config(
            builder.AmigaPartitionSpec("DH1", 1 * GIB, "PFS3",
                                       software=["Internet"]),
            builder.AmigaPartitionSpec("DH2", None, "PFS3",
                                       software=["Internet"])))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("DH1 and DH2", problems[0])

    def test_a_kind_this_tool_does_not_have_is_refused(self):
        problems = self.about_software(self.config(
            builder.AmigaPartitionSpec("DH1", None, "PFS3",
                                       software=["Spreadsheets"])))
        self.assertIn("Spreadsheets", problems[0])

    def test_a_drive_that_cannot_be_written_is_refused(self):
        problems = self.about_software(self.config(
            builder.AmigaPartitionSpec("DH1", None, "SFS",
                                       software=["Internet"])))
        self.assertIn("SFS", problems[0])

    def test_amigaos_keeps_its_own_places(self):
        for destination, ours in (("Libs", True), ("C", True),
                                  ("Devs/AHI", True), ("WBStartup", True),
                                  ("Prefs/Env-Archive/Sys", True), ("", True),
                                  ("Utilities/ClickToFront", False),
                                  ("Programs", False), ("AmiSSL", False)):
            self.assertEqual(packages.in_amigaos(destination), ours,
                             destination)

    def test_workbenchs_own_drawers_never_move_whole(self):
        """Emu68's tools are the only package in Tools; Tools is Workbench's."""
        self.assertEqual({p.key for p in packages.CATALOGUE
                          if "tools" in packages.top_drawers(p)},
                         {"emu68tools"})
        self.assertFalse(packages.owns_drawer("emu68tools", "Tools"))
        self.assertTrue(packages.owns_drawer("amissl", "AmiSSL"))
        for drawer in ("Utilities", "Prefs", "System", "C", "Libs"):
            for package in packages.CATALOGUE:
                self.assertFalse(packages.owns_drawer(package.key, drawer),
                                 (package.key, drawer))

    def test_a_saved_setup_remembers_it(self):
        config = self.config(builder.AmigaPartitionSpec(
            "DH1", None, "PFS3", software=["Internet"]))
        self.assertEqual(jobs.from_dict(jobs.to_dict(config)), config)


class AStacksCommandsAreItsOwn(_Scratch):
    """A newer same-named command from another stack is not a newer copy."""

    def test_a_stacks_files_always_take_the_place(self):
        here = self.scratch()
        command = here / "AddNetInterface"
        command.write_bytes(b"\0\0\x03\xf3 lwip's")
        library = here / "codesets.library"
        library.write_bytes(b"\0\0\x03\xf3 codesets")
        stack = next(p.key for p in packages.CATALOGUE
                     if p.role == packages.ROLE_TCP_IP_STACK)
        other = next(p.key for p in packages.CATALOGUE if not p.role)
        made = builder._displacing(
            [(str(command), "C"), (str(library), "Libs")],
            {(str(command), "C"): stack, (str(library), "Libs"): other})
        #  None: no version check, so the stack's copy goes on.
        self.assertIsNone(made["C/AddNetInterface"])
        #  Anything else keeps its copy, so a newer one on the drive stays.
        self.assertEqual(made["Libs/codesets.library"], str(library))


class TestJobs(_Scratch):
    def test_round_trip(self):
        config = builder.BuildConfig(
            mode=builder.BuildMode.IMAGE, target="/dev/sdz", target_is_device=True,
            source_image="/x/pimiga.img.xz",
            boot_options=bootcfg.BootOptions(hdmi_group=2, hdmi_mode=82, vbr_move=True),
            amiga_partitions=[builder.AmigaPartitionSpec("DH0", 2 * GIB, "PFS3", True, 0)])
        path = self.scratch() / "job.json"
        jobs.save(config, path)
        self.assertEqual(jobs.load(path), config)


class TestValidation(_Scratch):
    def test_rejects_two_flexible_partitions(self):
        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target="/tmp/x.img",
            amiga_partitions=[builder.AmigaPartitionSpec("DH0", None),
                              builder.AmigaPartitionSpec("DH1", None)])
        self.assertTrue(any("remaining space" in p for p in config.validate()))

    def test_rejects_image_mode_without_a_source(self):
        config = builder.BuildConfig(mode=builder.BuildMode.IMAGE, target="/tmp/x.img")
        self.assertTrue(any("source image" in p.lower() for p in config.validate()))

    def test_rejects_wifi_without_password(self):
        config = builder.BuildConfig(target="/tmp/x.img", wifi_ssid="net")
        self.assertTrue(any("WiFi" in p for p in config.validate()))


class TestFullBuild(_Scratch):
    """Build a real image end to end and read the result back."""

    def test_fresh_build_produces_a_valid_card(self):
        folder = self.scratch()
        target = folder / "card.img"
        emu68_dir = folder / "emu68"
        emu68_dir.mkdir()
        (emu68_dir / "Emu68-pistorm32lite").write_bytes(os.urandom(300_000))
        (emu68_dir / "start4.elf").write_bytes(os.urandom(50_000))
        (emu68_dir / "config.txt").write_text("kernel=placeholder\ngpu_mem=64\n")
        rom = folder / "kick.rom"
        rom.write_bytes(TestKickstart.rom())

        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target=str(target),
            image_size=2 * GIB, boot_size=128 * MIB,
            emu68_prepared_dir=str(emu68_dir),
            kickstart_path=str(rom),
            amiga_partitions=[
                builder.AmigaPartitionSpec("DH0", 512 * MIB, "FFS-INTL", True, 0),
                builder.AmigaPartitionSpec("DH1", None, "PFS3", False, -128)],
            boot_options=bootcfg.BootOptions(hdmi_group=2, hdmi_mode=82, vc4_mem=32),
            wifi_ssid="Amiga", wifi_password="password1",
        )
        builder.run_build(config, QUIET)

        with open(target, "rb") as handle:
            parts = mbr.read_table(handle)
            self.assertEqual(parts[0].type_id, mbr.TYPE_FAT32_LBA)
            self.assertEqual(parts[1].type_id, mbr.TYPE_AMIGA)

            fs = fat32.Fat32(handle, parts[0].start_bytes)
            names = {e.name for e in fs.listdir("/")}
            self.assertIn("Emu68-pistorm32lite", names)
            self.assertIn("kick.rom", names)
            self.assertIn("wpa_supplicant.conf", names)
            text = fs.read_bytes("config.txt").decode()
            self.assertIn("kernel=Emu68-pistorm32lite", text)
            self.assertIn("initramfs kick.rom", text)
            self.assertIn("gpu_mem=64", text)          # upstream value preserved
            self.assertEqual(fs.read_bytes("cmdline.txt").decode().strip(),
                             "vc4.mem=32")
            self.assertEqual(fs.read_bytes("kick.rom"), rom.read_bytes())

            table = rdb.Rdb.read(handle, parts[1].start_bytes)
            self.assertEqual([p.drive_name for p in table.partitions], ["DH0", "DH1"])
            self.assertTrue(table.partitions[0].bootable)

    def test_a_boot_only_card_claims_nothing_beyond_the_boot_partition(self):
        """Emu68 and a Kickstart, with the Amiga's storage left to itself.

        For a machine whose drive is somebody else's - a second card in a CF
        adapter, a disk on the IDE port. An *empty* Amiga partition would not
        do: it still takes the rest of the card and still comes up asking to
        be initialised.
        """
        folder = self.scratch()
        target = folder / "bootonly.img"
        emu68_dir = folder / "emu68"
        emu68_dir.mkdir()
        (emu68_dir / "Emu68-pistorm32lite").write_bytes(os.urandom(300_000))
        (emu68_dir / "config.txt").write_text("kernel=placeholder\n")
        rom = folder / "kick.rom"
        rom.write_bytes(TestKickstart.rom())

        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target=str(target),
            image_size=2 * GIB, boot_size=128 * MIB,
            emu68_prepared_dir=str(emu68_dir), kickstart_path=str(rom),
            boot_only=True, amiga_partitions=[],
        )
        self.assertEqual(config.validate(), [],
                         "no Amiga drive is the point, not a mistake")
        builder.run_build(config, QUIET)

        with open(target, "rb") as handle:
            #  read_table returns all four slots, so count the used ones.
            parts = [p for p in mbr.read_table(handle) if p.sector_count]
            #  The card says what it is: one partition, and no 0x76 entry
            #  claiming the rest of it.
            self.assertEqual(len(parts), 1, [str(p) for p in parts])
            self.assertEqual(parts[0].type_id, mbr.TYPE_FAT32_LBA)
            self.assertNotIn(mbr.TYPE_AMIGA,
                             [p.type_id for p in mbr.read_table(handle)])
            #  ...and it still boots: the whole point is a usable Emu68 card.
            fs = fat32.Fat32(handle, parts[0].start_bytes)
            names = {e.name for e in fs.listdir("/")}
            self.assertIn("Emu68-pistorm32lite", names)
            self.assertIn("kick.rom", names)
            self.assertIn("config.txt", names)
            self.assertEqual(fs.read_bytes("kick.rom"), rom.read_bytes())

    def test_a_boot_only_card_says_what_it_cannot_carry(self):
        """The ticks are not silently dropped - the build says so first."""
        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target="/tmp/x.img",
            image_size=2 * GIB, boot_size=128 * MIB,
            boot_only=True, amiga_partitions=[],
            install_amigaos=True, package_keys=["whdload"],
        )
        said = " ".join(config.concerns())
        self.assertIn("Emu68 and the Kickstart only", said)
        self.assertIn("Workbench install", said)
        self.assertIn("package", said)
        #  And the warning about a card with nothing on its drives does not
        #  also fire: there are no drives, which is what was asked for.
        self.assertNotIn("Nothing is being put on the Amiga drives", said)

    def test_a_boot_only_bare_hdf_is_a_contradiction(self):
        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target="/tmp/x.hdf",
            image_size=2 * GIB, boot_size=128 * MIB,
            boot_only=True, output_hdf=True, amiga_partitions=[],
        )
        self.assertTrue([p for p in config.validate() if "Choose one" in p],
                        config.validate())

    def test_image_mode_writes_and_then_expands(self):
        folder = self.scratch()
        source = folder / "source.img"
        emu68_dir = folder / "emu68"
        emu68_dir.mkdir()
        (emu68_dir / "Emu68-pistorm").write_bytes(os.urandom(100_000))
        (emu68_dir / "config.txt").write_text("kernel=placeholder\n")

        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target=str(source),
            image_size=512 * MIB, boot_size=96 * MIB,
            emu68_prepared_dir=str(emu68_dir),
            amiga_partitions=[builder.AmigaPartitionSpec("DH0", None, "PFS3", True, 0)],
        ), QUIET)

        target = folder / "target.img"
        with open(target, "wb") as handle:
            handle.truncate(2 * GIB)

        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.IMAGE, target=str(target),
            source_image=str(source), emu68_prepared_dir=str(emu68_dir),
            boot_options=bootcfg.BootOptions(hdmi_automatic=True),
            expand_to_fill=True,
            extra_partitions=[builder.AmigaPartitionSpec("DH1", None, "PFS3",
                                                         False, -128)],
        ), QUIET)

        with open(target, "rb") as handle:
            parts = mbr.read_table(handle)
            amiga = next(p for p in parts if p.type_id == mbr.TYPE_AMIGA)
            #  The 0x76 partition should now reach the end of the 2 GiB target.
            self.assertGreater(amiga.size_bytes, 1800 * MIB)
            table = rdb.Rdb.read(handle, amiga.start_bytes)
            self.assertEqual([p.drive_name for p in table.partitions], ["DH0", "DH1"])
            #  The pre-existing partition must be untouched.
            self.assertTrue(table.partitions[0].bootable)
            self.assertGreater(table.partitions[1].size_bytes(table.geometry), 1 * GIB)

    def test_update_leaves_the_amiga_drives_alone(self):
        from unittest import mock
        folder = self.scratch()
        card = folder / "card.img"
        emu68_dir = folder / "emu68"
        emu68_dir.mkdir()
        (emu68_dir / "Emu68-pistorm").write_bytes(os.urandom(100_000))
        (emu68_dir / "config.txt").write_text("kernel=placeholder\n")
        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target=str(card),
            image_size=512 * MIB, boot_size=96 * MIB,
            emu68_prepared_dir=str(emu68_dir),
            amiga_partitions=[builder.AmigaPartitionSpec("DH0", None, "PFS3", True, 0)],
        ), QUIET)
        with mock.patch.object(builder, "check_and_repair") as repair, \
                mock.patch.object(builder, "_expand") as expand:
            builder.run_build(builder.BuildConfig(
                mode=builder.BuildMode.CUSTOMISE, target=str(card),
                emu68_prepared_dir=str(emu68_dir), expand_to_fill=True,
                repair_rdb=True, patch_display=True,
            ), QUIET)
        repair.assert_not_called()
        expand.assert_not_called()

    @staticmethod
    def make_hdf(path: Path, size: int, *, driver: bytes = b"") -> rdb.Rdb:
        """Write a small Amiga hard disk image with an RDB at block 0."""
        geometry = rdb.Geometry()
        blocks = size // 512
        parts = rdb.layout(geometry, blocks, [("DH0", None, rdb.DOSTYPE_PDS3)])
        filesystems = [rdb.FileSystem(rdb.DOSTYPE_PDS3, driver)] if driver else []
        table = rdb.Rdb(geometry=geometry, partitions=parts, filesystems=filesystems,
                        cylinders=geometry.cylinders_for(blocks))
        with open(path, "wb") as handle:
            handle.truncate(size)
            table.write(handle, 0)
        return table

    def test_hdf_import_builds_a_card_around_the_image(self):
        folder = self.scratch()
        hdf = folder / "disk.hdf"
        self.make_hdf(hdf, 200 * MIB)
        emu68_dir = folder / "emu68"
        emu68_dir.mkdir()
        (emu68_dir / "Emu68-pistorm32lite").write_bytes(os.urandom(50_000))
        (emu68_dir / "config.txt").write_text("kernel=placeholder\n")

        target = folder / "card.img"
        builder.run_build(builder.BuildConfig(pfs3_binary=self.pfs3(),
            mode=builder.BuildMode.HDF, target=str(target),
            image_size=512 * MIB, boot_size=96 * MIB,
            hdf_image=str(hdf), emu68_prepared_dir=str(emu68_dir),
        ), QUIET)

        with open(target, "rb") as handle:
            parts = mbr.read_table(handle)
            boot = next(p for p in parts if p.type_id == mbr.TYPE_FAT32_LBA)
            amiga = next(p for p in parts if p.type_id == mbr.TYPE_AMIGA)
            #  Emu68 must be on the boot partition we built around the image.
            fs = fat32.Fat32(handle, boot.start_bytes)
            self.assertIn("Emu68-pistorm32lite", {e.name for e in fs.listdir("/")})
            #  and the image's own RDB must be readable at the 0x76 partition.
            table = rdb.Rdb.read(handle, amiga.start_bytes)
            self.assertEqual([p.drive_name for p in table.partitions], ["DH0"])
            self.assertEqual(table.partitions[0].dostype, rdb.DOSTYPE_PDS3)

    def test_bare_hdf_without_an_rdb_is_wrapped(self):
        """A single-partition image gets an RDB built around it.

        ClassicWB's System_*.hdf files are a bare FFS file system with no
        partition table; Emu68 looks for an RDB at the start of the 0x76
        partition, so the image has to be offset and described.
        """
        folder = self.scratch()
        hdf = folder / "bare.hdf"
        blocks = 2048 * 100                       # exactly 100 cylinders at 16x128
        payload = bytearray(blocks * 512)
        payload[0:4] = b"DOS\x01"
        marker_bytes = os.urandom(64)
        payload[512:512 + 64] = marker_bytes      # something to find later
        hdf.write_bytes(bytes(payload))

        info = builder.inspect_hdf(hdf)
        self.assertIsNone(info.table)
        self.assertEqual(info.bare_dostype, rdb.DOSTYPE_FFS)

        target = folder / "card.img"
        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.HDF, target=str(target),
            image_size=512 * MIB, boot_size=96 * MIB,
            hdf_image=str(hdf), emu68_prepared_dir=EMU68,
            amiga_partitions=[builder.AmigaPartitionSpec("DH0", None, "FFS", True, 0)],
        ), QUIET)

        with open(target, "rb") as handle:
            amiga = next(p for p in mbr.read_table(handle)
                         if p.type_id == mbr.TYPE_AMIGA)
            table = rdb.Rdb.read(handle, amiga.start_bytes)
            self.assertEqual(len(table.partitions), 1)
            part = table.partitions[0]
            self.assertEqual(part.dostype, rdb.DOSTYPE_FFS)
            self.assertTrue(part.bootable)
            #  The declared partition must be exactly as big as the image, or
            #  the file system's bitmap would not cover the whole partition.
            self.assertEqual(part.blocks(table.geometry), blocks)
            #  ...and the image data must start exactly at the partition start.
            handle.seek(amiga.start_bytes + part.start_block(table.geometry) * 512)
            self.assertEqual(handle.read(4), b"DOS\x01")
            handle.seek(amiga.start_bytes
                        + part.start_block(table.geometry) * 512 + 512)
            self.assertEqual(handle.read(64), marker_bytes)

    def test_geometry_is_chosen_to_divide_the_image_exactly(self):
        for blocks in (1024000, 1024001, 999999, 2048, 63):
            geometry = builder.geometry_dividing(blocks)
            self.assertEqual(blocks % geometry.cyl_blocks, 0, f"{blocks} blocks")

    def test_hdf_too_big_for_the_card_is_refused(self):
        folder = self.scratch()
        hdf = folder / "disk.hdf"
        self.make_hdf(hdf, 400 * MIB)
        target = folder / "card.img"
        with self.assertRaises(RuntimeError) as caught:
            builder.run_build(builder.BuildConfig(pfs3_binary=self.pfs3(),
                mode=builder.BuildMode.HDF, target=str(target),
                image_size=300 * MIB, boot_size=96 * MIB,
                hdf_image=str(hdf), emu68_prepared_dir=EMU68), QUIET)
        self.assertIn("Amiga partition is only", str(caught.exception))

    def test_filesystem_driver_is_lifted_from_a_donor_image(self):
        """A PFS3 handler can be taken out of an existing .hdf's RDB."""
        folder = self.scratch()
        donor = folder / "donor.hdf"
        driver = b"\x00\x00\x03\xf3" + os.urandom(9_000)
        self.make_hdf(donor, 200 * MIB, driver=driver)

        target = folder / "card.img"
        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target=str(target),
            image_size=512 * MIB, boot_size=96 * MIB, emu68_prepared_dir=EMU68,
            pfs3_binary=str(donor),
            amiga_partitions=[builder.AmigaPartitionSpec("DH0", None, "PDS3", True, 0)],
        ), QUIET)

        with open(target, "rb") as handle:
            amiga = next(p for p in mbr.read_table(handle)
                         if p.type_id == mbr.TYPE_AMIGA)
            table = rdb.Rdb.read(handle, amiga.start_bytes)
        self.assertEqual(len(table.filesystems), 1)
        self.assertEqual(table.filesystems[0].dostype, rdb.DOSTYPE_PDS3)
        self.assertTrue(table.filesystems[0].seglist.startswith(driver))

    def test_image_larger_than_target_is_refused(self):
        folder = self.scratch()
        source = folder / "big.img"
        with open(source, "wb") as handle:
            handle.truncate(1 * GIB)
        target = folder / "small.img"
        with open(target, "wb") as handle:
            handle.truncate(256 * MIB)
        config = builder.BuildConfig(mode=builder.BuildMode.IMAGE, target=str(target),
                                     source_image=str(source), install_emu68=False)
        with self.assertRaises(RuntimeError) as caught:
            builder.run_build(config, QUIET)
        self.assertIn("but the target is only", str(caught.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class RebuildingOneDrive(_Scratch):
    """Rewrite one drive on a card that already exists, and nothing else.

    Asked for as "choose to overwrite a partition on the target and only
    write that partition out": a System drive rebuilt with new software,
    without writing the 60 GB of games beside it again. The promise is that
    every byte outside the chosen drive is left exactly as it was.
    """

    def tree(self, name: str, files: dict[str, bytes]) -> Path:
        root = self.scratch() / name
        for path, data in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(data)
        return root

    def card(self, *, amiga_only: bool = False) -> tuple[Path, Path]:
        system = self.tree("system", {
            "S/Startup-Sequence": b"LoadWB\n", "C/Dir": b"dir",
            "Libs/old.library": b"x" * 4000})
        games = self.tree("games", {"Games/Old/Game": b"old game" * 500})
        target = self.scratch() / "card.img"
        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.FRESH, pfs3_binary=self.pfs3(), target=str(target),
            image_size=400 * MIB, boot_size=96 * MIB, emu68_prepared_dir=EMU68,
            install_emu68=not amiga_only, amiga_only=amiga_only,
            amiga_partitions=[
                builder.AmigaPartitionSpec("DH0", 120 * MIB, "PFS3", True, 0,
                                           content_folder=str(system),
                                           volume_name="System"),
                builder.AmigaPartitionSpec("DH1", 120 * MIB, "PFS3", False,
                                           -128, content_folder=str(games),
                                           volume_name="Games"),
                builder.AmigaPartitionSpec("DH2", None, "PFS3", False, -128,
                                           volume_name="Work")],
        ), QUIET)
        return target, games

    def region(self, target: Path, drive: str) -> tuple[int, int]:
        with open(target, "rb") as handle:
            base, table = builder.find_rdb(handle)
        part = next(p for p in table.partitions if p.drive_name == drive)
        start = part.byte_offset(table.geometry, base)
        return start, start + part.size_bytes(table.geometry)

    def rebuild(self, target: Path, drive: str, folder: Path, **extra) -> None:
        builder.run_build(builder.BuildConfig(
            mode=builder.BuildMode.REWRITE, target=str(target),
            rewrite_drive=drive, install_emu68=False,
            amiga_partitions=[builder.AmigaPartitionSpec(
                drive, None, "PFS3", False, 0, content_folder=str(folder),
                volume_name="Games")],
            **extra), QUIET)

    def check_only_the_drive_changed(self, amiga_only: bool) -> None:
        target, _games = self.card(amiga_only=amiga_only)
        before = target.read_bytes()
        newer = self.tree("newer", {"Games/New/Game": b"new game" * 700})
        self.rebuild(target, "DH1", newer)
        after = target.read_bytes()
        start, end = self.region(target, "DH1")
        self.assertEqual(before[:start], after[:start],
                         "nothing before the drive may change")
        self.assertEqual(before[end:], after[end:],
                         "nothing after the drive may change")
        self.assertNotEqual(before[start:end], after[start:end])
        names = [d.volume for d in builder.list_drives(target)]
        self.assertEqual(names, ["System", "Games", "Work"])
        from pistorm_imager.core import amigaos            # noqa: PLC0415
        volume, _label = amigaos.open_amiga_volume(target, "DH1")
        try:
            found = {path for path, entry in volume.walk() if not entry.is_dir}
        finally:
            volume.f.close()
        self.assertIn("Games/New/Game", found)
        self.assertNotIn("Games/Old/Game", found,
                         "the drive is rebuilt, not added to")

    def test_only_the_chosen_drive_changes_on_a_card(self):
        self.check_only_the_drive_changed(amiga_only=False)

    def test_only_the_chosen_drive_changes_on_a_bare_amiga_drive(self):
        #  The A1200's IDE CF card: no MBR, the RDB at block 0.
        self.check_only_the_drive_changed(amiga_only=True)

    def test_a_drive_the_card_has_not_got_is_refused(self):
        target, games = self.card()
        before = target.read_bytes()
        with self.assertRaises(RuntimeError) as caught:
            self.rebuild(target, "DH7", games)
        self.assertIn("DH0, DH1, DH2", str(caught.exception))
        self.assertEqual(before, target.read_bytes())

    def test_amigaos_only_goes_on_the_drive_that_boots(self):
        target, games = self.card()
        with self.assertRaises(RuntimeError) as caught:
            self.rebuild(target, "DH2", games, install_amigaos=True,
                         adf_folder=str(self.scratch()))
        self.assertIn("boots from", str(caught.exception))

    def test_a_stray_write_is_refused_rather_than_made(self):
        import io                                           # noqa: PLC0415
        handle = io.BytesIO(bytes(1000))
        confined = builder._Confined(handle, 100, 200, "DH1")
        confined.seek(150)
        confined.write(b"x" * 50)
        confined.seek(190)
        with self.assertRaises(RuntimeError):
            confined.write(b"x" * 20)
        confined.seek(10)
        with self.assertRaises(RuntimeError):
            confined.write(b"x")
        self.assertEqual(handle.getvalue().count(b"x"), 50)

    def test_the_drive_must_be_named(self):
        config = builder.BuildConfig(mode=builder.BuildMode.REWRITE,
                                     target="/tmp/card.img", rewrite_drive="")
        self.assertTrue([p for p in config.validate() if "which drive" in p])


class TheTaskDecidesTheShape(unittest.TestCase):
    """Every task makes a card that can work; no switch can unmake it.

    The build mode used to sit beside three switches - install Emu68, Emu68
    only, Amiga drives only - and the rules that kept them apart were checked
    for a new card alone. A drive image with "Emu68 only" left on was
    silently not written, and a boot partition could be made with no Emu68.
    """

    def test_every_task_shape_is_allowed(self):
        for task in builder.Task:
            with self.subTest(task.name):
                config = task.shape(builder.BuildConfig(
                    target="/tmp/x.img",
                    #  A split build is one with somewhere else to put the
                    #  drives; without it, it is a new card.
                    drives_target=("/tmp/drives.img"
                                   if task is builder.Task.SPLIT else "")))
                self.assertEqual(config.shape_problems(), [])
                self.assertIs(config.task, task)

    def test_the_combinations_no_task_makes_are_refused_in_every_mode(self):
        bad = [
            dict(mode=builder.BuildMode.HDF, boot_only=True),
            dict(mode=builder.BuildMode.HDF, amiga_only=True,
                 install_emu68=False),
            dict(mode=builder.BuildMode.IMAGE, boot_only=True),
            dict(mode=builder.BuildMode.REWRITE, amiga_only=True),
            dict(mode=builder.BuildMode.FRESH, install_emu68=False),
            dict(mode=builder.BuildMode.HDF, install_emu68=False),
        ]
        for given in bad:
            with self.subTest(given):
                config = builder.BuildConfig(target="/tmp/x.img", **given)
                self.assertTrue(config.shape_problems())
                self.assertTrue(config.validate())
                self.assertIsNone(config.task)

    def test_emu68_is_a_choice_only_where_a_boot_partition_exists(self):
        for task in (builder.Task.PREPARED, builder.Task.UPDATE):
            for emu68 in (True, False):
                config = task.shape(builder.BuildConfig(
                    target="/tmp/x.img", install_emu68=emu68))
                self.assertEqual(config.install_emu68, emu68)
                self.assertIs(config.task, task)

    def test_software_that_cannot_go_on_is_refused_before_the_build(self):
        config = builder.Task.NEW_CARD.shape(builder.BuildConfig(
            target="/tmp/x.img", package_keys=["scummvm"],
            package_display="native"))
        said = " ".join(config.validate())
        self.assertIn("ScummVM", said)
        self.assertIn("cannot go on this card", said)


class APiStormWithItsDrivesElsewhere(_Scratch):
    """The Pi boots from one card; Workbench is on another, on the IDE port.

    Asked for as "split the installation to allow workbench etc. to be
    installed into a different drive/image than the sd card that the pi
    boots from". One set of choices, two targets, one build.
    """

    def test_one_build_writes_the_boot_card_and_the_drives(self):
        folder = self.scratch()
        system = folder / "system"
        (system / "S").mkdir(parents=True)
        (system / "S" / "Startup-Sequence").write_bytes(b"LoadWB\n")
        (system / "C").mkdir()
        (system / "C" / "Dir").write_bytes(b"dir")
        boot, drives = folder / "boot.img", folder / "drives.img"
        config = builder.Task.SPLIT.shape(builder.BuildConfig(
            target=str(boot), image_size=300 * MIB, boot_size=96 * MIB,
            pfs3_binary=self.pfs3(), drives_target=str(drives), drives_image_size=200 * MIB,
            emu68_prepared_dir=EMU68,
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0, content_folder=str(system),
                volume_name="System")]))
        self.assertIs(config.task, builder.Task.SPLIT)
        builder.run_build(config, QUIET)
        with open(boot, "rb") as handle:
            parts = [p for p in mbr.read_table(handle) if not p.empty]
        self.assertEqual([p.type_id for p in parts], [mbr.TYPE_FAT32_LBA],
                         "the boot card is Emu68 and nothing else")
        with open(drives, "rb") as handle:
            base, table = builder.find_rdb(handle)
        self.assertEqual(base, 0, "the drives start with their RDB, for the "
                                  "IDE port")
        self.assertEqual([p.drive_name for p in table.partitions], ["DH0"])
        names = [d.volume for d in builder.list_drives(drives)]
        self.assertEqual(names, ["System"])

    def test_the_build_log_does_not_ask_for_it_either(self):
        #  Each half used to log its own concerns, and the drives half said
        #  the boot card had to be built separately - while writing it.
        folder = self.scratch()
        notes: list[str] = []

        class Listening(Progress):
            def log(self, message: str) -> None:
                notes.append(message)

        config = builder.Task.SPLIT.shape(builder.BuildConfig(
            target=str(folder / "boot.img"), image_size=300 * MIB,
            boot_size=96 * MIB, pfs3_binary=self.pfs3(), drives_target=str(folder / "drives.img"),
            drives_image_size=200 * MIB, emu68_prepared_dir=EMU68,
            rtg_display=True, machine_key="a1200",
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0)]))
        builder.run_build(config, Listening())
        self.assertFalse([n for n in notes if "the Pi's half of that" in n],
                         notes)

    def test_the_drives_do_not_ask_for_the_boot_card_being_written(self):
        #  An RTG drive on the IDE port needs the Pi's half on the boot card,
        #  and a drives-only build says to build one. A split build is
        #  building it, and was telling you to anyway.
        shape = dict(target="/tmp/boot.img", rtg_display=True,
                     machine_key="a1200",
                     amiga_partitions=[builder.AmigaPartitionSpec(
                         "DH0", None, "PFS3", True, 0)])
        alone = builder.Task.AMIGA_DRIVE.shape(builder.BuildConfig(**shape))
        split = builder.Task.SPLIT.shape(builder.BuildConfig(
            drives_target="/tmp/drives.img", emu68_prepared_dir=EMU68,
            **shape))
        said = "the Pi's half of that lives"
        self.assertTrue([c for c in alone.concerns() if said in c],
                        "a drive on its own still says so")
        self.assertFalse([c for c in split.concerns() if said in c])

    def test_the_boot_card_does_not_miss_the_drives_software(self):
        #  RTG on, the essential RTG driver ticked: it goes on the drives,
        #  and the Pi's half - which installs no software - said it was
        #  not being installed at all.
        essential = [p.key for p in builder.packages.CATALOGUE
                     if p.rtg_only and p.essential]
        split = builder.Task.SPLIT.shape(builder.BuildConfig(
            target="/tmp/boot.img", drives_target="/tmp/drives.img",
            rtg_display=True, machine_key="a1200", emu68_prepared_dir=EMU68,
            package_display=next(d.value for d in machines.Display
                                 if d.uses_rtg),
            package_keys=essential,
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0)]))
        self.assertFalse([c for c in split.concerns()
                          if "Picasso96" in c or "is not being installed" in c],
                         split.concerns())
        missing = dataclasses.replace(split, package_keys=[])
        self.assertTrue([c for c in missing.concerns()
                         if "is not being installed" in c],
                        "left off the drives, it is still said")

    def test_the_plan_describes_each_half_as_what_it_is(self):
        from pistorm_imager.core import presets                 # noqa: PLC0415
        split = builder.Task.SPLIT.shape(builder.BuildConfig(
            target="/tmp/boot.img", drives_target="/tmp/drives.img",
            machine_key="a1200", emu68_prepared_dir=EMU68,
            boot_options=bootcfg.BootOptions(vc4_mem=64),
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0)]))
        text = presets.describe(split, presets.Detected())
        boot, drives = text.split("The Amiga drives")
        self.assertNotIn("HDToolBox", boot,
                         "the Pi's card has no Amiga drive to format")
        self.assertNotIn("PFS3", boot)
        self.assertIn("Emu68 options", boot,
                      "said with the card they are written to")
        self.assertNotIn("Emu68 options", drives)

    def test_the_two_targets_must_differ(self):
        config = builder.Task.SPLIT.shape(builder.BuildConfig(
            target="/tmp/same.img", drives_target="/tmp/same.img"))
        self.assertTrue([p for p in config.validate() if "same target" in p])

    def test_only_a_new_card_can_split(self):
        config = builder.BuildConfig(mode=builder.BuildMode.IMAGE,
                                     target="/tmp/a.img",
                                     drives_target="/tmp/b.img")
        self.assertTrue(config.shape_problems())


class SdCardDriverOptions(unittest.TestCase):
    """sd.clock, sd.low_speed and sd.verbose, and the emmc.* spelling."""

    MODERN = SettingsEmu68MovedIntoOverlays.MODERN

    def test_the_overlay_for_the_fitted_pi_carries_all_of_them_on_one_line(self):
        options = bootcfg.BootOptions(sd_unit0_rw=True, sd_clock=75,
                                      sd_verbose=1)
        for pi, overlay in (("pi3", "sdhc"), ("pi4", "emmc"), ("cm4", "emmc")):
            with self.subTest(pi):
                config = bootcfg.ConfigTxt("")
                options.apply_config(
                    config, overlays=self.MODERN,
                    sd_overlay=bootcfg.sd_overlay_for(pi))
                self.assertIn(f"dtoverlay={overlay},unit0=rw,clock=75,verbose=1",
                              config.text())
                self.assertEqual(config.text().count("dtoverlay="), 1)

    def test_low_speed_is_a_bare_parameter(self):
        config = bootcfg.ConfigTxt("")
        bootcfg.BootOptions(sd_low_speed=True).apply_config(
            config, overlays=self.MODERN, sd_overlay="sdhc")
        self.assertIn("dtoverlay=sdhc,low_speed", config.text())

    def test_without_overlays_the_driver_prefix_follows_the_pi(self):
        options = bootcfg.BootOptions(sd_clock=75, sd_low_speed=True,
                                      sd_verbose=2)
        self.assertEqual(options.cmdline(sd_overlay="sdhc"),
                         "sd.low_speed sd.clock=75 sd.verbose=2")
        self.assertEqual(options.cmdline(sd_overlay="emmc"),
                         "emmc.low_speed emmc.clock=75 emmc.verbose=2")

    def test_an_unnamed_pi_gets_both_prefixes(self):
        line = bootcfg.BootOptions(sd_clock=75).cmdline()
        self.assertIn("emmc.clock=75", line)
        self.assertIn("sd.clock=75", line)

    def test_nothing_is_written_for_the_defaults(self):
        options = bootcfg.BootOptions(sd_verbose=0)
        self.assertEqual(options.cmdline(), "")
        self.assertEqual(options.overlay_lines(self.MODERN, "emmc"), [])

    def test_ranges_and_the_clock_with_low_speed_are_refused(self):
        self.assertEqual(bootcfg.BootOptions(sd_clock=50,
                                             sd_verbose=2).problems(), [])
        for options in (bootcfg.BootOptions(sd_clock=0),
                        bootcfg.BootOptions(sd_clock=300),
                        bootcfg.BootOptions(sd_verbose=3),
                        bootcfg.BootOptions(sd_clock=75, sd_low_speed=True)):
            with self.subTest(options):
                self.assertTrue(options.problems())

    def test_a_job_with_a_bad_value_does_not_validate(self):
        config = builder.BuildConfig(
            target="x.img", boot_options=bootcfg.BootOptions(sd_verbose=7))
        self.assertTrue(any("verbosity" in p for p in config.validate()))


class CompatibilityOptions(unittest.TestCase):
    """cs_dist, checksum_rom, copy_rom, the floppy swaps and one_slot."""

    def test_each_is_written_as_the_word_emu68_reads(self):
        options = bootcfg.BootOptions(
            chip_slowdown=True, cs_dist=4, checksum_rom=True, copy_rom=512,
            swap_df0_with_df2=True, one_slot=True)
        self.assertEqual(
            options.cmdline(),
            "swap_df0_with_df2 chip_slowdown cs_dist=4 checksum_rom "
            "copy_rom=512 one_slot")

    def test_the_other_floppy_swap_is_spelled_the_same_way(self):
        self.assertEqual(
            bootcfg.BootOptions(swap_df0_with_df3=True).cmdline(),
            "swap_df0_with_df3")

    def test_nothing_is_written_by_default(self):
        self.assertEqual(bootcfg.BootOptions().cmdline(), "")

    def test_they_stay_on_the_cmdline_on_a_release_with_overlays(self):
        modern = SettingsEmu68MovedIntoOverlays.MODERN
        options = bootcfg.BootOptions(cs_dist=2, copy_rom=256,
                                      checksum_rom=True, one_slot=True)
        self.assertEqual(options.cmdline(overlays=modern),
                         "cs_dist=2 checksum_rom copy_rom=256 one_slot")
        self.assertEqual(options.overlay_lines(modern, "emmc"), [])

    def test_ranges_are_held(self):
        for value in (1, 8):
            self.assertEqual(bootcfg.BootOptions(cs_dist=value).problems(), [])
        for value in (0, 9, -1):
            self.assertTrue(bootcfg.BootOptions(cs_dist=value).problems())
        for size in bootcfg.COPY_ROM_SIZES:
            self.assertEqual(bootcfg.BootOptions(copy_rom=size).problems(), [])
        for size in (0, 128, 1000, 4096):
            self.assertTrue(bootcfg.BootOptions(copy_rom=size).problems())

    def test_the_floppy_swaps_exclude_each_other(self):
        pairs = [("swap_df0_with_df1", "swap_df0_with_df2"),
                 ("swap_df0_with_df1", "swap_df0_with_df3"),
                 ("swap_df0_with_df2", "swap_df0_with_df3")]
        for first, second in pairs:
            with self.subTest(first, second=second):
                options = bootcfg.BootOptions(**{first: True, second: True})
                self.assertTrue(options.problems())
        for name in bootcfg.FLOPPY_SWAPS:
            self.assertEqual(bootcfg.BootOptions(**{name: True}).problems(), [])

    def test_one_slot_is_for_the_pistorm32_lite_build_only(self):
        options = bootcfg.BootOptions(one_slot=True)
        lite = builder.BuildConfig(target="x.img", boot_options=options,
                                   variant="pistorm32lite")
        classic = builder.BuildConfig(target="x.img", boot_options=options,
                                      variant="pistorm")
        refused = lambda config: any("One-slot" in p for p in config.validate())
        self.assertFalse(refused(lite))
        self.assertTrue(refused(classic))

    def test_a_distance_with_no_slowdown_is_said_not_refused(self):
        config = builder.BuildConfig(
            target="x.img", boot_options=bootcfg.BootOptions(cs_dist=3))
        self.assertTrue(any("distance" in c
                            for c in config.boot_option_concerns()))
        config.boot_options.chip_slowdown = True
        self.assertFalse(any("distance" in c
                             for c in config.boot_option_concerns()))


class DiagnosticOptions(unittest.TestCase):
    """debug, async_log, buptest and bupiter."""

    MODERN = SettingsEmu68MovedIntoOverlays.MODERN

    def test_a_release_with_overlays_gets_the_diagnostic_overlay(self):
        options = bootcfg.BootOptions(debug=True, buptest=512, bupiter=3)
        config = bootcfg.ConfigTxt("")
        options.apply_config(config, overlays=self.MODERN)
        self.assertIn("dtoverlay=diagnostic,debug,buptest,bupsize=512,"
                      "bupiter=3", config.text())
        self.assertEqual(options.cmdline(overlays=self.MODERN), "")

    def test_an_older_release_reads_them_from_the_cmdline(self):
        options = bootcfg.BootOptions(debug=True, buptest=512, bupiter=3)
        self.assertEqual(options.cmdline(), "debug buptest=512 bupiter=3")

    def test_the_async_log_has_no_overlay_and_stays_on_the_cmdline(self):
        options = bootcfg.BootOptions(async_log=True)
        self.assertEqual(options.overlay_lines(self.MODERN, "emmc"), [])
        self.assertEqual(options.cmdline(overlays=self.MODERN), "async_log")

    def test_a_release_with_overlays_but_no_diagnostic_one_falls_back(self):
        without = self.MODERN - {"diagnostic"}
        options = bootcfg.BootOptions(debug=True, buptest=64)
        self.assertEqual(options.overlay_lines(without), [])
        self.assertEqual(options.cmdline(overlays=without),
                         "debug buptest=64")

    def test_nothing_is_written_by_default(self):
        options = bootcfg.BootOptions()
        self.assertEqual(options.cmdline(), "")
        self.assertEqual(options.overlay_lines(self.MODERN), [])

    def test_ranges_and_a_pass_count_with_no_test_are_refused(self):
        self.assertEqual(
            bootcfg.BootOptions(buptest=2048, bupiter=1).problems(), [])
        for options in (bootcfg.BootOptions(buptest=0),
                        bootcfg.BootOptions(buptest=4096),
                        bootcfg.BootOptions(buptest=64, bupiter=0),
                        bootcfg.BootOptions(bupiter=5)):
            with self.subTest(options):
                self.assertTrue(options.problems())


class OverclockPresets(unittest.TestCase):
    """Named overclock presets per Pi model, in place of the one switch."""

    SHIPPED = "kernel=Emu68\n#force_turbo=1\n#over_voltage=4\n#arm_freq=1800\n"

    def written(self, preset, pi=""):
        config = bootcfg.ConfigTxt(self.SHIPPED)
        bootcfg.BootOptions(overclock=preset).apply_config(config, pi_model=pi)
        return {line.split("=")[0]: line.split("=")[1]
                for line in config.text().splitlines()
                if "=" in line and not line.startswith("#")}

    def test_the_old_switch_on_is_the_preset_it_wrote(self):
        self.assertEqual(bootcfg.BootOptions(overclock=True).overclock, "mild")
        self.assertEqual(self.written(True, "pi4"),
                         {"kernel": "Emu68", "force_turbo": "1",
                          "over_voltage": "4", "arm_freq": "1800"})

    def test_the_old_switch_off_is_off(self):
        self.assertEqual(bootcfg.BootOptions(overclock=False).overclock, "off")
        self.assertEqual(self.written(False, "pi4"), {"kernel": "Emu68"})

    def test_an_old_job_file_loads_as_a_preset(self):
        from pistorm_imager.core import jobs
        payload = jobs.to_dict(builder.BuildConfig(target="x.img"))
        payload["config"]["boot_options"]["overclock"] = True
        config = jobs.from_dict(payload)
        self.assertEqual(config.boot_options.overclock, "mild")

    def test_none_leaves_what_the_release_shipped(self):
        config = bootcfg.ConfigTxt(self.SHIPPED)
        bootcfg.BootOptions().apply_config(config, pi_model="pi4")
        self.assertEqual(config.text(), self.SHIPPED)

    def test_each_model_has_its_own_numbers(self):
        self.assertEqual(self.written("max", "pi4")["arm_freq"], "2000")
        self.assertEqual(self.written("max", "cm4")["arm_freq"], "2000")
        self.assertEqual(self.written("max", "pi3")["arm_freq"], "1500")
        self.assertEqual(self.written("mild", "pi3")["arm_freq"], "1450")

    def test_an_unnamed_pi_gets_the_pi_4_numbers(self):
        self.assertEqual(self.written("max")["arm_freq"], "2000")

    def test_no_preset_goes_past_the_voltage_the_firmware_allows_without_force(self):
        #  The documentation allows over_voltage above 6 only with
        #  force_turbo=1 and, from 0 up, treats that as the warranty bit.
        for preset, models in bootcfg.OVERCLOCK_PRESETS.items():
            for pi, chosen in models.items():
                with self.subTest(preset=preset, pi=pi):
                    self.assertLessEqual(chosen.over_voltage, 6)

    def test_every_preset_covers_every_pi_and_rises_with_its_name(self):
        pis = set(bootcfg.SD_OVERLAYS)
        for preset in ("mild", "max"):
            self.assertEqual(set(bootcfg.OVERCLOCK_PRESETS[preset]), pis)
        for pi in pis:
            mild = bootcfg.OVERCLOCK_PRESETS["mild"][pi]
            top = bootcfg.OVERCLOCK_PRESETS["max"][pi]
            self.assertLess(mild.arm_freq, top.arm_freq)
            self.assertLessEqual(mild.over_voltage, top.over_voltage)

    def test_a_made_up_preset_is_refused(self):
        self.assertTrue(bootcfg.BootOptions(overclock="turbo").problems())
