"""The build plan: what a build would write, without writing or fetching it."""
import contextlib
import io
import shutil
import socket
import sys
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager import cli  # noqa: E402
from pistorm_imager.core import (bootcfg, builder, devices, emu68, firstboot,  # noqa: E402
                                 jobs, mbr, packages, plan, rdb)
from pistorm_imager.core.util import MIB  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hdf import make_hdf  # noqa: E402

GIB = 1024 * MIB


def forbidden(name):
    def refuse(*_a, **_k):
        raise AssertionError(f"{name} was called during a dry run")
    return refuse


@contextlib.contextmanager
def nothing_happens():
    """Every way a build writes, unmounts or downloads, made to fail."""
    targets = [
        (builder, "run_build"), (builder, "_open_target"),
        (builder, "_write_partition_table"),
        (devices, "unmount_all"), (devices, "check_writable"),
        (devices, "reread_partition_table"),
        (emu68, "fetch_releases"), (emu68, "get_release_archive"),
        (emu68, "fetch_firmware"), (emu68, "extract"),
        (packages, "download_archive"), (packages, "fetch"),
        (packages, "unpack"), (socket.socket, "connect"),
    ]
    with contextlib.ExitStack() as stack:
        for owner, attribute in targets:
            stack.enter_context(mock.patch.object(
                owner, attribute, forbidden(attribute)))
        yield


class Scratch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pistorm-plan-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)


def fresh(**changes):
    return builder.BuildConfig(**{"target": "/nonexistent/card.img",
                                  "image_size": 8 * GIB, **changes})


class NothingIsDone(Scratch):
    def test_a_plan_writes_unmounts_and_downloads_nothing(self):
        keys = [p.key for p in packages.CATALOGUE if p.default]
        config = fresh(package_keys=keys, wifi_ssid="Home",
                       wifi_password="hunter2")
        with nothing_happens():
            made = plan.build_plan(config)
        self.assertTrue(made.partitions and made.packages)
        self.assertFalse(Path(config.target).exists())

    def test_a_card_is_only_measured_not_opened_for_writing(self):
        config = builder.BuildConfig(target="/dev/sdz", target_is_device=True)
        opened = []

        def read_size(path):
            opened.append(path)
            return 16 * GIB
        with nothing_happens(), mock.patch.object(
                devices, "device_size", read_size):
            made = plan.build_plan(config)
        self.assertEqual(opened, ["/dev/sdz"])
        self.assertEqual(made.target_size, 16 * GIB)

    def test_the_password_is_not_in_the_plan(self):
        made = plan.build_plan(fresh(wifi_ssid="Home",
                                     wifi_password="hunter2"))
        self.assertNotIn("hunter2", made.text())
        self.assertIn("'Home'", made.text())


class FreshCard(Scratch):
    def test_the_partitions_follow_the_layout_the_build_writes(self):
        config = fresh()
        made = plan.build_plan(config)
        boot, amiga = builder.partition_layout(config, 8 * GIB)
        mbr_rows = [p for p in made.partitions if p.table == "MBR"]
        self.assertEqual([(p.size, p.filesystem) for p in mbr_rows],
                         [(boot.size_bytes, "FAT32 (0x0C)"),
                          (amiga.size_bytes, "Rigid Disk (0x76)")])
        drives = [p for p in made.partitions if p.table == "RDB"]
        self.assertEqual([(p.name, p.filesystem) for p in drives],
                         [("DH0", "FFS-INTL")])
        self.assertLessEqual(drives[0].size, amiga.size_bytes)
        self.assertGreater(drives[0].size, amiga.size_bytes - 8 * MIB)

    def test_drives_share_the_card_in_the_sizes_asked_for(self):
        config = fresh(amiga_partitions=[
            builder.AmigaPartitionSpec("DH0", GIB, "FFS-INTL", True, 0),
            builder.AmigaPartitionSpec("DH1", None, "FFS-INTL", False, -128)])
        drives = [p for p in plan.build_plan(config).partitions
                  if p.table == "RDB"]
        self.assertAlmostEqual(drives[0].size, GIB, delta=MIB)
        self.assertGreater(drives[1].size, 6 * GIB)

    def test_a_boot_only_card_claims_nothing_more(self):
        made = plan.build_plan(fresh(boot_only=True))
        self.assertEqual([p.name for p in made.partitions], ["1: boot"])
        self.assertIn("unclaimed", made.partitions[0].note)

    def test_a_drive_for_an_amiga_controller_has_no_boot_partition(self):
        made = plan.build_plan(fresh(amiga_only=True, install_emu68=False))
        self.assertEqual([p.table for p in made.partitions], ["RDB"])
        self.assertTrue(any("No MBR" in n for n in made.notes))
        self.assertEqual(made.boot_files, [])

    def test_the_boot_settings_are_listed(self):
        options = bootcfg.BootOptions(gpu_mem=64, swap_df0_with_df1=True,
                                      extra_cmdline="foo=bar")
        made = plan.build_plan(fresh(
            boot_options=options, kickstart_path="/roms/kick.rom"))
        self.assertIn("gpu_mem=64", made.config_txt)
        self.assertIn("initramfs kick.rom", made.config_txt)
        self.assertEqual(made.cmdline_txt, "swap_df0_with_df1 foo=bar")
        self.assertIn("kick.rom", [f.path for f in made.boot_files])

    def test_what_the_release_decides_is_said_not_fetched(self):
        made = plan.build_plan(fresh())
        self.assertIn(plan.RELEASE_UNREAD, made.unknown)

    def test_a_local_release_gives_the_overlay_settings(self):
        folder = self.dir / "emu68"
        (folder / "overlays").mkdir(parents=True)
        (folder / "overlays" / "emu68.dtbo").write_bytes(b"")
        (folder / "kernel.img").write_bytes(b"")
        options = bootcfg.BootOptions(vbr_move=True)
        made = plan.build_plan(fresh(boot_options=options,
                                     emu68_prepared_dir=str(folder)))
        self.assertNotIn("vbr_move", made.cmdline_txt)
        self.assertNotIn(plan.RELEASE_UNREAD, made.unknown)

    def test_problems_and_concerns_are_the_builds_own(self):
        config = fresh(install_amigaos=True, adf_folder="/nowhere/adf")
        made = plan.build_plan(config)
        self.assertEqual(made.problems, config.validate())
        self.assertEqual(made.concerns, config.concerns())
        self.assertFalse(made.ok)
        self.assertIn("Problems", made.text())

    def test_a_split_build_plans_both_targets(self):
        config = fresh(drives_target="/nonexistent/drives.img",
                       drives_image_size=4 * GIB)
        made = plan.build_plan(config)
        self.assertEqual([p.name for p in made.partitions], ["1: boot"])
        self.assertIsNotNone(made.companion)
        self.assertEqual(made.companion.target, "/nonexistent/drives.img")
        self.assertEqual([p.table for p in made.companion.partitions], ["RDB"])


class Software(Scratch):
    def keys(self, *wanted):
        return [p.key for p in packages.CATALOGUE if p.key in wanted] \
            or [p.key for p in packages.CATALOGUE if p.default][:4]

    def test_what_a_package_needs_comes_with_it(self):
        chosen = next(p for p in packages.CATALOGUE if p.requires
                      and p.download and p.suits(
                          *builder.BuildConfig().package_screen()))
        made = plan.build_plan(fresh(package_keys=[chosen.key]))
        listed = [p.key for p in made.packages]
        for need in packages.expand([chosen.key]):
            if need in listed:
                self.assertIn(need, listed)
        mine = next(p for p in made.packages if p.key == chosen.key)
        self.assertEqual(mine.why, "chosen")
        others = [p for p in made.packages if p.key != chosen.key]
        self.assertTrue(all(p.why.startswith("needed by") for p in others
                            if p.key in packages.expand([chosen.key])))

    def test_every_package_lists_its_version_and_its_files(self):
        keys = [p.key for p in packages.CATALOGUE if p.default]
        made = plan.build_plan(fresh(package_keys=keys))
        self.assertTrue(all(p.version for p in made.packages))
        placed = [f.path for files in made.drives.values() for f in files]
        self.assertTrue(any(p.startswith("C/") for p in placed))

    def test_a_kind_of_software_kept_on_another_drive_is_listed_there(self):
        keyed = next(p for p in packages.CATALOGUE
                     if p.download and p.download.places_files
                     and p.category is not packages.Category.SYSTEM
                     and p.suits(*builder.BuildConfig().package_screen()))
        config = fresh(
            package_keys=[keyed.key],
            amiga_partitions=[
                builder.AmigaPartitionSpec("DH0", GIB, "FFS-INTL", True, 0),
                builder.AmigaPartitionSpec(
                    "DH1", None, "FFS-INTL", False, -128,
                    software=[keyed.category.value])])
        made = plan.build_plan(config)
        self.assertIn(keyed.key, [p.key for p in made.packages])
        self.assertEqual(
            next(p.drive for p in made.packages if p.key == keyed.key), "DH1")

    def test_written_files_follow_what_is_chosen(self):
        item = next((p, w) for p in packages.CATALOGUE if p.download
                    for w in p.download.write
                    if not (w.unless or w.only_with or w.not_with or w.when)
                    and not packages.PLACEHOLDER.search(w.text)
                    and p.suits(*builder.BuildConfig().package_screen()))
        package, written = item
        made = plan.build_plan(fresh(package_keys=[package.key]))
        placed = [f for files in made.drives.values() for f in files]
        self.assertTrue(any(f.path.endswith(written.name)
                            and f.source == "written by this tool"
                            for f in placed))

    def test_an_archive_that_is_unpacked_whole_is_not_opened(self):
        staged = next(p for p in packages.CATALOGUE
                      if p.download and not p.download.places_files
                      and p.download.stage
                      and p.suits(*builder.BuildConfig().package_screen()))
        with nothing_happens():
            made = plan.build_plan(fresh(package_keys=[staged.key]))
        self.assertTrue(any(staged.label in line and "files inside" in line
                            for line in made.unknown))

    def test_installers_are_queued_for_the_first_boot_or_left(self):
        needs = next(p for p in packages.CATALOGUE
                     if p.download and packages.installs_itself(p)
                     and not p.run_by_hand
                     and p.suits(*builder.BuildConfig().package_screen()))
        for choice, queued in ((firstboot.FIRST_BOOT, True),
                               (firstboot.LEAVE, False)):
            config = fresh(package_keys=[needs.key, packages.INSTALLER_KEY],
                           installers=choice)
            made = plan.build_plan(config)
            text = "\n".join(made.first_boot)
            if queued:
                self.assertIn(needs.label, text)
                self.assertIn("WBStartup", text)
            else:
                self.assertIn("Storage/Install", text)
                self.assertNotIn("WBStartup", text)


class EveryPackage(unittest.TestCase):
    def test_each_one_can_be_planned_alone_with_what_it_needs(self):
        for package in packages.CATALOGUE:
            config = fresh(package_keys=[package.key])
            with nothing_happens():
                made = plan.build_plan(config)
            listed = [p.key for p in made.packages]
            self.assertEqual(listed, config.installed_package_keys(),
                             package.key)
            self.assertEqual(
                len(listed), len(set(listed)), package.key)


class AnHdfAndAnImage(Scratch):
    def test_an_amiga_drive_image_shows_its_own_drives(self):
        path = self.dir / "disk.hdf"
        geometry = rdb.Geometry()
        make_hdf(path, 64 * MIB, [rdb.Partition(
            "WORK", 2, 100, rdb.DOSTYPE_FFS_INTL, bootable=True)])
        config = fresh(mode=builder.BuildMode.HDF, hdf_image=str(path))
        with nothing_happens():
            made = plan.build_plan(config)
        drives = [p for p in made.partitions if p.table == "RDB"]
        self.assertEqual([(p.name, p.note) for p in drives],
                         [("WORK", "from the image; boots")])
        self.assertEqual(drives[0].size, 99 * geometry.cyl_bytes)
        self.assertEqual([p.name for p in made.partitions
                          if p.table == "MBR"], ["1: boot", "2: Amiga"])
        self.assertTrue(made.boot_files)

    def test_an_image_too_big_for_the_card_is_a_problem(self):
        path = self.dir / "disk.hdf"
        make_hdf(path, 64 * MIB, [rdb.Partition(
            "WORK", 2, 100, rdb.DOSTYPE_FFS_INTL, bootable=True)])
        config = fresh(mode=builder.BuildMode.HDF, hdf_image=str(path),
                       image_size=300 * MIB, boot_size=256 * MIB)
        made = plan.build_plan(config, target_size=300 * MIB)
        self.assertTrue(any("needs" in p and "Amiga partition" in p
                            for p in made.problems), made.problems)

    def test_an_image_is_written_as_it_is(self):
        path = self.dir / "card.img"
        path.write_bytes(b"")
        with open(path, "r+b") as handle:
            handle.truncate(64 * MIB)
            mbr.write_table(handle, [
                mbr.MbrPartition(0, 0x80, mbr.TYPE_FAT32_LBA, 8192, 65536),
                mbr.MbrPartition(1, 0, mbr.TYPE_AMIGA, 73728, 40000)])
        config = builder.BuildConfig(
            mode=builder.BuildMode.IMAGE, source_image=str(path),
            target=str(self.dir / "out.img"), image_size=64 * MIB,
            install_emu68=False)
        with nothing_happens():
            made = plan.build_plan(config)
        self.assertEqual([(p.table, p.size) for p in made.partitions],
                         [("MBR", 65536 * 512), ("MBR", 40000 * 512)])
        self.assertTrue(any("as it is" in n for n in made.notes))
        self.assertIn("The Emu68 already on the card is kept.", made.notes)

    def test_a_compressed_image_leaves_its_layout_for_later(self):
        path = self.dir / "card.img.gz"
        import gzip                                          # noqa: PLC0415
        with gzip.open(path, "wb") as handle:
            handle.write(b"\0" * MIB)
        config = builder.BuildConfig(
            mode=builder.BuildMode.IMAGE, source_image=str(path),
            target=str(self.dir / "out.img"), image_size=64 * MIB)
        made = plan.build_plan(config)
        self.assertTrue(any("compressed image" in u for u in made.unknown))

    def test_updating_a_card_leaves_the_drives_alone(self):
        config = builder.BuildConfig(
            mode=builder.BuildMode.CUSTOMISE, target="/dev/sdz",
            install_emu68=False, wifi_ssid="Home")
        with mock.patch.object(devices, "device_size", lambda _p: GIB):
            made = plan.build_plan(config)
        self.assertEqual(made.partitions, [])
        self.assertTrue(any("boot partition is updated" in n
                            for n in made.notes))
        self.assertIn("wpa_supplicant.conf",
                      [f.path for f in made.boot_files])

    def test_rebuilding_a_drive_writes_no_boot_partition(self):
        config = builder.BuildConfig(
            mode=builder.BuildMode.REWRITE, target="/dev/sdz",
            rewrite_drive="DH1", install_emu68=False)
        with mock.patch.object(devices, "device_size", lambda _p: GIB):
            made = plan.build_plan(config)
        self.assertEqual((made.boot_files, made.config_txt), ([], []))
        self.assertTrue(any("DH1 is formatted" in n for n in made.notes))


class DryRunOnTheCommandLine(Scratch):
    def run_cli(self, config):
        job = jobs.save(config, self.dir / "job.json")
        out, err = io.StringIO(), io.StringIO()
        with nothing_happens(), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli.main(["build", "--job", str(job), "--dry-run"])
        return code, out.getvalue(), err.getvalue()

    def test_it_prints_the_plan_and_exits_cleanly(self):
        target = self.dir / "card.img"
        code, out, _err = self.run_cli(fresh(target=str(target)))
        self.assertEqual(code, 0)
        self.assertIn("Partitions", out)
        self.assertIn("1: boot", out)
        self.assertFalse(target.exists())

    def test_a_job_that_would_be_refused_exits_non_zero(self):
        code, out, _err = self.run_cli(
            fresh(install_amigaos=True, adf_folder="/nowhere/adf"))
        self.assertEqual(code, 1)
        self.assertIn("Problems, which stop the build", out)
        self.assertIn("ADF folder not found", out)

    def test_the_password_is_not_printed(self):
        _code, out, err = self.run_cli(fresh(wifi_ssid="Home",
                                             wifi_password="hunter2"))
        self.assertNotIn("hunter2", out + err)

    def test_a_split_build_prints_both_halves(self):
        code, out, _err = self.run_cli(fresh(
            drives_target=str(self.dir / "drives.img")))
        self.assertEqual(code, 0)
        self.assertIn("Boot card of a split build", out)
        self.assertIn("Amiga drives of a split build", out)


if __name__ == "__main__":
    unittest.main()
