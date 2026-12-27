"""Changing the software on a card that is already built."""
import contextlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pistorm_imager import cli  # noqa: E402
from pistorm_imager.core import (amigafs, amigaos, builder, installed, journal,  # noqa: E402
                                 jobs, packages, plan, rdb, software)
from pistorm_imager.core.util import Progress  # noqa: E402

QUIET = Progress()
BLOCKS = 8000


class Card(unittest.TestCase):
    """A small FFS volume in a temp file, built the way a build builds one."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="pistorm-sw-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.image = self.folder / "vol.img"
        with open(self.image, "w+b") as handle:
            handle.truncate(BLOCKS * amigafs.BLOCK)
        self.handle = open(self.image, "r+b")
        self.addCleanup(self.handle.close)

    def source(self, name: str, files: dict[str, bytes]) -> str:
        top = self.folder / "src" / name
        for relative, data in files.items():
            path = top / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return str(top)

    def fresh(self, pairs, credit, keys=("fblit",)):
        """Format, install the overlays, write the record; return config."""
        config = builder.BuildConfig(target=str(self.image),
                                     package_keys=list(keys))
        volume = amigafs.VolumeWriter.format(self.handle, 0, BLOCKS, "Test")
        spec = builder.AmigaPartitionSpec(overlays=list(pairs))
        landings = builder.Landings()
        builder._apply_overlays(volume, spec, None, QUIET, landings)
        builder._write_manifest_now(volume, config, pairs, credit, QUIET,
                                    landings)
        volume.close()
        return config

    def reader(self):
        return amigafs.Volume(self.handle, 0, BLOCKS)


class ManifestV2(Card):
    def test_the_record_round_trips(self):
        src = self.source("pw", {"PW": b"program", "Docs/PW.guide": b"guide"})
        pair = (src, "Programs/PW")
        self.fresh([pair], {pair: "fblit"})
        found = installed.read(self.reader())
        self.assertFalse(found.legacy)
        package = found.packages["fblit"]
        self.assertEqual(package.label, packages.CATALOGUE_BY_KEY["fblit"].label)
        self.assertEqual(package.dirs, ["Programs/PW"])
        self.assertEqual(package.files["Programs/PW/PW"],
                         installed.digest(b"program"))
        self.assertEqual(package.files["Programs/PW/Docs/PW.guide"],
                         installed.digest(b"guide"))
        self.assertIn("C:FBlit >NIL:", package.startup)

    def test_the_readable_half_is_still_there(self):
        src = self.source("pw", {"PW": b"program"})
        pair = (src, "Programs/PW")
        self.fresh([pair], {pair: "fblit"})
        vol = self.reader()
        text = vol.read_file(vol.find(installed.MANIFEST_PATH)).decode("latin-1")
        self.assertIn("Delete SYS:", text)
        self.assertTrue(all(line.startswith(";") or "/" in line or line == ""
                            or "." in line for line in text.splitlines()))

    def test_a_version_1_record_is_legacy(self):
        text = ("; What the PiStorm imager put on this card.\n"
                "; Written 01-Jan-2026 10:00.\n;\n"
                "; Delete SYS:<path>.\n"
                "\n; FBlit\nPrograms/FBlit  ; whole drawer, 2 files\n"
                "\n; These lines were added to the end of S:User-Startup,\n"
                ";     C:FBlit >NIL:\n")
        found = installed.parse(text)
        self.assertTrue(found.legacy)
        self.assertEqual(found.legacy_labels, ["FBlit"])
        self.assertEqual(found.packages, {})

    def test_no_record_is_not_legacy(self):
        amigafs.VolumeWriter.format(self.handle, 0, BLOCKS, "Test").close()
        found = installed.read(self.reader())
        self.assertFalse(found.present)
        self.assertFalse(found.legacy)


class StartupBlocks(unittest.TestCase):
    def test_each_package_sits_between_its_own_markers(self):
        lines = builder._marked_lines([("a", ["one", "two"]), ("", ["x"]),
                                       ("b", [])])
        self.assertEqual(lines, [";BEGIN pistorm:a", "one", "two",
                                 ";END pistorm:a", "x"])


class Removal(Card):
    def setUp(self):
        super().setUp()
        one = self.source("one", {"One": b"1" * 3000, "Docs/One.guide": b"g",
                                  "Libs/shared.library": b"lib"})
        two = self.source("two", {"Two": b"2"})
        self.pairs = [(one, "Programs/One"), (two, "Programs/Two")]
        self.credit = {self.pairs[0]: "lha", self.pairs[1]: "installer"}
        self.fresh(self.pairs, self.credit, keys=("lha", "installer"))

    def open(self):
        return amigafs.ExistingWriter.open(self.handle, 0, BLOCKS)

    def remove(self, key, mutate=None):
        writer = self.open()
        if mutate:
            mutate(writer)
        record = installed.read(writer)
        package = record.packages[key]
        others = [p for k, p in record.packages.items() if k != key]
        report = software.remove_package(writer, package, others)
        software.write_record(writer, others)
        writer.close()
        return report

    def test_untouched_files_and_the_drawer_go(self):
        report = self.remove("lha")
        self.assertTrue(report.clean, report.kept)
        vol = self.reader()
        self.assertIsNone(vol.find("Programs/One"))
        self.assertIsNone(vol.find("Programs/One.info"))
        self.assertIsNotNone(vol.find("Programs/Two/Two"))
        self.assertEqual(list(installed.read(vol).packages), ["installer"])

    def test_an_edited_file_is_kept_and_so_is_its_drawer(self):
        def edit(writer):
            drawer = writer.find("Programs/One").block
            writer.replace_file(drawer, "One", b"mine")
        report = self.remove("lha", edit)
        self.assertIn("Programs/One/One", [p for p, _ in report.kept])
        vol = self.reader()
        self.assertEqual(vol.read_file(vol.find("Programs/One/One")), b"mine")
        self.assertIsNone(vol.find("Programs/One/Docs"))

    def test_a_stranger_file_keeps_the_drawer(self):
        def add(writer):
            writer.write_file(writer.find("Programs/One").block, "notes", b"x")
        report = self.remove("lha", add)
        self.assertIn("Programs/One", [p for p, _ in report.kept])
        self.assertIsNotNone(self.reader().find("Programs/One/notes"))
        self.assertIsNone(self.reader().find("Programs/One/One"))

    def test_a_users_empty_drawer_survives_inside_a_kept_drawer(self):
        def add(writer):
            drawer = writer.find("Programs/One").block
            writer.mkdir(drawer, "MyEmpty")
            keep = writer.mkdir(drawer, "Keep")
            writer.write_file(keep, "mine", b"x")
        self.remove("lha", add)
        vol = self.reader()
        self.assertIsNotNone(vol.find("Programs/One/MyEmpty"))
        self.assertIsNotNone(vol.find("Programs/One/Keep/mine"))
        self.assertIsNone(vol.find("Programs/One/Docs"))

    def test_a_drawer_of_only_empty_drawers_goes(self):
        def add(writer):
            writer.mkdir(writer.find("Programs/One").block, "MyEmpty")
        self.remove("lha", add)
        self.assertIsNone(self.reader().find("Programs/One"))

    def test_a_file_a_remaining_package_lists_stays(self):
        writer = self.open()
        record = installed.read(writer)
        two = record.packages["installer"]
        two.files["Programs/One/Libs/shared.library"] = \
            record.packages["lha"].files["Programs/One/Libs/shared.library"]
        report = software.remove_package(writer, record.packages["lha"], [two])
        writer.close()
        self.assertIn("Programs/One/Libs/shared.library",
                      [p for p, _ in report.kept])
        self.assertIsNotNone(self.reader().find(
            "Programs/One/Libs/shared.library"))

    def test_a_file_that_is_gone_is_not_an_error(self):
        def lose(writer):
            writer.delete(writer.find("Programs/One").block, "One")
        report = self.remove("lha", lose)
        self.assertEqual(report.gone, ["Programs/One/One"])
        self.assertIsNone(self.reader().find("Programs/One"))

    def test_the_bitmap_stays_true(self):
        free = self.open().free_blocks
        self.remove("lha")
        after = self.open().free_blocks
        self.assertGreater(after, free)
        root = self.reader().read_block(self.reader().root)
        import struct
        self.assertEqual(struct.unpack_from(">i", root, 312)[0], -1)


class UserStartup(Card):
    def card(self, text=None):
        volume = amigafs.VolumeWriter.format(self.handle, 0, BLOCKS, "Test")
        if text is not None:
            volume.write_file(volume.makedirs("S"), "User-Startup",
                              text.encode("latin-1"))
        volume.close()
        return amigafs.ExistingWriter.open(self.handle, 0, BLOCKS)

    def text(self):
        vol = self.reader()
        return vol.read_file(vol.find("S/User-Startup")).decode("latin-1")

    def record(self, key, lines):
        return installed.InstalledPackage(key, key, "", {}, [], lines)

    def test_lines_go_in_under_markers_with_a_guard(self):
        writer = self.card()
        added = software.add_startup(writer, [("a", ["C:A"])], 10)
        writer.close()
        self.assertEqual(added, ["a"])
        self.assertEqual(self.text().split("\n")[-6:],
                         ["FailAt 21", ";BEGIN pistorm:a", "C:A",
                          ";END pistorm:a", "FailAt 10", ""])

    def test_a_second_package_goes_inside_the_existing_guard(self):
        writer = self.card()
        software.add_startup(writer, [("a", ["C:A"])], 10)
        software.add_startup(writer, [("b", ["C:B"])], 10)
        software.add_startup(writer, [("b", ["C:B"])], 10)     # twice: no-op
        writer.close()
        lines = self.text().split("\n")
        self.assertEqual(lines.count(";BEGIN pistorm:b"), 1)
        self.assertEqual(lines[-3:], [";END pistorm:b", "FailAt 10", ""])
        self.assertEqual(lines.count("FailAt 21"), 1)

    def test_an_identical_block_is_removed_and_the_reset_kept(self):
        writer = self.card()
        software.add_startup(writer, [("a", ["C:A"]), ("b", ["C:B"])], 10)
        report = software.RemoveReport("a")
        software._remove_startup(writer, self.record("a", ["C:A"]), report)
        writer.close()
        self.assertTrue(report.startup_removed)
        lines = self.text().split("\n")
        self.assertNotIn("C:A", lines)
        self.assertEqual(lines[-6:], ["FailAt 21", ";BEGIN pistorm:b", "C:B",
                                     ";END pistorm:b", "FailAt 10", ""])

    def test_an_edited_block_is_left(self):
        writer = self.card()
        software.add_startup(writer, [("a", ["C:A"])], 10)
        report = software.RemoveReport("a")
        software._remove_startup(writer, self.record("a", ["C:A", "C:Z"]),
                                 report)
        writer.close()
        self.assertFalse(report.startup_removed)
        self.assertIn("edited", report.startup_note)
        self.assertIn("C:A", self.text())

    def test_the_users_own_lines_survive(self):
        writer = self.card("Assign Mine: SYS:Mine\n")
        software.add_startup(writer, [("a", ["C:A"])], 21)
        software._remove_startup(writer, self.record("a", ["C:A"]),
                                 software.RemoveReport("a"))
        writer.close()
        self.assertEqual(self.text().strip().splitlines()[0],
                         "Assign Mine: SYS:Mine")
        self.assertNotIn("C:A", self.text())


class Drive(Card):
    """A card image with a partition table and one FFS drive on it."""

    def setUp(self):
        super().setUp()
        self.table = rdb.Rdb(
            partitions=[rdb.Partition("DH0", 2, 40, rdb.DOSTYPE_FFS_INTL)],
            cylinders=64)
        geometry = self.table.geometry
        part = self.table.partitions[0]
        self.start = part.byte_offset(geometry)
        self.blocks = part.blocks(geometry)
        self.size = (part.high_cyl + 2) * geometry.cyl_blocks * amigafs.BLOCK
        with open(self.image, "r+b") as handle:
            handle.truncate(self.size)
            handle.write(self.table.to_bytes())

    def build(self, pairs, credit, keys):
        config = builder.BuildConfig(target=str(self.image),
                                     package_keys=list(keys))
        with open(self.image, "r+b") as handle:
            volume = amigafs.VolumeWriter.format(
                handle, self.start, self.blocks, "Test")
            volume.makedirs("S")
            spec = builder.AmigaPartitionSpec(overlays=list(pairs))
            landings = builder.Landings()
            builder._apply_overlays(volume, spec, None, QUIET, landings)
            builder._write_manifest_now(volume, config, pairs, credit, QUIET,
                                        landings)
            volume.close()

    def volume(self, handle):
        return amigafs.Volume(handle, self.start, self.blocks)

    def job(self, **changes):
        return builder.BuildConfig(
            target=str(self.image), mode=builder.BuildMode.SOFTWARE,
            install_emu68=False, **changes)


class Refusals(Drive):
    def test_a_card_with_no_record_is_refused(self):
        with open(self.image, "r+b") as handle:
            amigafs.VolumeWriter.format(handle, self.start, self.blocks,
                                        "Test").makedirs("S")
        card = builder.inspect_software_card(self.job(package_keys=["installer"]))
        self.assertIn("no record", card.refusal)

    def test_a_pfs3_drive_is_listed_and_refused(self):
        self.table.partitions[0].dostype = rdb.DOSTYPE_PFS3
        with open(self.image, "r+b") as handle:
            handle.seek(0)
            handle.write(self.table.to_bytes())
            amigaos.make_volume(handle, self.start, self.blocks, "Test",
                                rdb.DOSTYPE_PFS3).close()
        card = builder.inspect_software_card(self.job(package_keys=["installer"]))
        self.assertIn("PFS3 drives cannot be changed in place", card.refusal)

    def test_an_ofs_drive_is_refused(self):
        self.table.partitions[0].dostype = 0x444F5300
        with open(self.image, "r+b") as handle:
            handle.seek(0)
            handle.write(self.table.to_bytes())
            handle.seek(self.start)
            handle.write(b"DOS\0")
        card = builder.inspect_software_card(self.job(package_keys=["installer"]))
        self.assertIn("only plain FFS", card.refusal)

    def test_validation_wants_something_to_do(self):
        self.assertTrue(self.job().validate())
        self.assertEqual(self.job(package_keys=["installer"]).validate(), [])

    def test_the_task_is_recognised(self):
        self.assertIs(self.job(package_keys=["installer"]).task,
                      builder.Task.SOFTWARE)


class Planning(unittest.TestCase):
    def plan(self, add, remove, have, script=None):
        return software.plan_changes(add, remove, have, script or {})

    def test_a_package_another_needs_cannot_be_taken_off(self):
        needer = next(p for p in packages.CATALOGUE if p.requires
                      and all(r in packages.CATALOGUE_BY_KEY
                              for r in p.requires))
        need = needer.requires[0]
        changes = self.plan([], [need], [need, needer.key])
        self.assertTrue(any(needer.label in p for p in changes.problems),
                        changes.problems)

    def test_taking_both_off_is_fine(self):
        needer = next(p for p in packages.CATALOGUE if p.requires
                      and all(r in packages.CATALOGUE_BY_KEY
                              for r in p.requires))
        need = needer.requires[0]
        changes = self.plan([], [need, needer.key], [need, needer.key])
        self.assertEqual(changes.problems, [])

    def test_a_clash_with_what_is_installed_is_reported(self):
        pair = next((a, b) for a in packages.CATALOGUE for b in packages.CATALOGUE
                    if a.key != b.key and any(c.refused and c.other == b.key
                                              for c in a.clashes))
        changes = self.plan([pair[0].key], [], [pair[1].key])
        self.assertTrue(changes.problems)

    def test_swapping_is_allowed(self):
        pair = next((a, b) for a in packages.CATALOGUE for b in packages.CATALOGUE
                    if a.key != b.key and any(c.refused and c.other == b.key
                                              for c in a.clashes))
        changes = self.plan([pair[0].key], [pair[1].key], [pair[1].key])
        self.assertEqual(changes.problems, [])

    def test_what_is_there_is_a_note_not_a_change(self):
        changes = self.plan(["lha"], ["installer"], ["lha"])
        self.assertTrue(changes.empty)
        self.assertEqual(len(changes.notes), 2)

    def test_boot_script_packages_are_refused(self):
        changes = self.plan(["lha"], [], [], {"lha": "x.library"})
        self.assertTrue(any("Startup-Sequence" in p for p in changes.problems))


class PlanAndCli(Drive):
    def setUp(self):
        super().setUp()
        one = self.source("one", {"One": b"1" * 3000})
        self.pair = (one, "Programs/One")
        self.build([self.pair], {self.pair: "lha"}, ["lha"])

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_the_plan_names_what_goes_and_what_comes(self):
        config = self.job(package_keys=["cardpatch"], software_remove=["lha"])
        made = plan.build_plan(config)
        self.assertTrue(made.ok, made.problems)
        text = made.text()
        self.assertIn("Software changes", text)
        self.assertIn("Take off", text)
        self.assertIn("Put on", text)
        self.assertEqual(self.image.stat().st_size, self.size)

    def test_a_dry_run_reads_and_does_not_write(self):
        before = self.image.read_bytes()
        job = self.folder / "job.json"
        jobs.save(self.job(package_keys=["cardpatch"],
                           software_remove=["lha"]), job)
        code, out = self.run_cli("build", "--job", str(job), "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("Software changes", out)
        self.assertEqual(self.image.read_bytes(), before)

    def test_a_dry_run_fails_on_a_problem(self):
        job = self.folder / "job.json"
        jobs.save(self.job(software_remove=["nonesuch"]), job)
        code, out = self.run_cli("build", "--job", str(job), "--dry-run")
        self.assertNotEqual(code, 0)

    def test_the_job_round_trips(self):
        job = self.folder / "job.json"
        config = self.job(package_keys=["cardpatch"], software_remove=["lha"],
                          software_drive="DH0")
        jobs.save(config, job)
        back = jobs.load(job)
        self.assertEqual((back.software_remove, back.software_drive,
                          back.task), (["lha"], "DH0", builder.Task.SOFTWARE))

    def test_list_says_what_is_installed(self):
        code, out = self.run_cli("software", "list", str(self.image), "--json")
        found = json.loads(out)
        self.assertEqual(code, 0)
        self.assertTrue(found["writable"])
        self.assertEqual([p["key"] for p in found["packages"]], ["lha"])
        code, text = self.run_cli("software", "list", str(self.image))
        self.assertIn("lha", text)


class InPlaceGuards(Card):
    def test_directory_cache_and_other_families_are_refused(self):
        for dostype in (0x444F5305, 0x444F5307, 0x46415401, 0x53465300):
            self.assertFalse(amigafs.can_change_in_place(dostype), dostype)
        self.assertTrue(amigafs.can_change_in_place(0x444F5301))
        self.assertTrue(amigafs.can_change_in_place(0x444F5303))

    def test_the_writer_refuses_a_directory_cache_volume(self):
        amigafs.VolumeWriter.format(self.handle, 0, BLOCKS, "Test").close()
        self.handle.seek(0)
        self.handle.write(struct.pack(">I", 0x444F5305))
        self.handle.flush()
        with self.assertRaises(amigafs.AmigaFsError):
            amigafs.ExistingWriter.open(self.handle, 0, BLOCKS)

    def test_a_change_keeps_the_creation_date(self):
        self.fresh([(self.source("one", {"a": b"A"}), "Programs/One")], {},
                   keys=())
        vol = self.reader()
        before = vol.read_block(vol.root)
        writer = amigafs.ExistingWriter.open(self.handle, 0, BLOCKS)
        writer.write_file(writer.root, "new", b"x")
        writer.close()
        after = vol.read_block(vol.root)
        self.assertEqual(after[484:496], before[484:496])
        self.assertNotEqual(after[472:484], before[472:484])


class SharedFiles(Card):
    def test_a_skipped_shared_file_is_listed_under_both(self):
        one = self.source("one", {"Libs/shared.library": b"lib", "One": b"1"})
        two = self.source("two", {"Libs/shared.library": b"lib", "Two": b"2"})
        pairs = [(one, "Programs/X"), (two, "Programs/X")]
        self.fresh(pairs, {pairs[0]: "lha", pairs[1]: "installer"},
                   keys=("lha", "installer"))
        found = installed.read(self.reader())
        shared = "Programs/X/Libs/shared.library"
        self.assertIn(shared, found.packages["lha"].files)
        self.assertIn(shared, found.packages["installer"].files)


class Journalling(Card):
    def test_a_refused_write_outside_the_drive_is_not_saved(self):
        class Wall:
            def __init__(self, handle):
                self._handle = handle

            def write(self, data):
                raise RuntimeError("refused")

            def __getattr__(self, name):
                return getattr(self._handle, name)

        self.handle.truncate(BLOCKS * 512 + 4096)
        saved = journal.Journal(Wall(self.handle), self.folder / "j.bin",
                                (0, BLOCKS * 512))
        self.handle.seek(BLOCKS * 512 + 512)
        with self.assertRaises(RuntimeError):
            saved.write(b"x" * 512)
        self.assertEqual(saved.records, 0)
        self.assertEqual(saved.revert(), 0)
        saved.discard()


    def test_revert_restores_the_image_byte_for_byte(self):
        self.fresh([(self.source("one", {"a": b"A" * 5000}), "Programs/One")],
                   {}, keys=())
        self.handle.flush()
        before = self.image.read_bytes()
        saved = journal.Journal(self.handle, self.folder / "j.bin")
        writer = amigafs.ExistingWriter.open(saved, 0, BLOCKS)
        free = bytes(writer._free)
        saved.skip = lambda at: free[at // 512] == 1

        class Boom(Exception):
            pass

        with self.assertRaises(Boom):
            writer.delete(writer.find("Programs/One").block, "a")
            writer.write_file(writer.root, "new", os.urandom(20000))
            writer.close()
            raise Boom()
        after = self.image.read_bytes()
        self.assertNotEqual(after, before)
        saved.revert()
        restored = self.image.read_bytes()
        #  Blocks that were free at the start are not saved, and need not be.
        for block in range(BLOCKS):
            if not free[block]:
                at = block * 512
                self.assertEqual(restored[at:at + 512], before[at:at + 512],
                                 block)
        reopened = amigafs.ExistingWriter.open(self.handle, 0, BLOCKS)
        self.assertEqual(reopened.free_blocks, sum(free))
        self.assertIsNotNone(reopened.find("Programs/One/a"))
        saved.discard()
        self.assertFalse((self.folder / "j.bin").exists())

    def test_it_will_not_start_without_somewhere_to_write(self):
        with self.assertRaises(OSError):
            journal.Journal(self.handle, self.folder / "no" / "such" / "j")


class EndToEnd(Drive):
    def test_add_and_remove_in_one_run(self):
        one = self.source("one", {"One": b"1" * 3000})
        pair = (one, "Programs/One")
        self.build([pair], {pair: "lha"}, ["lha"])
        user = self.source("keep", {})
        with open(self.image, "r+b") as handle:           # the user's own file
            writer = amigafs.ExistingWriter.open(handle, self.start, self.blocks)
            writer.write_file(writer.root, "Mine", b"mine")
            writer.close()
        two = self.source("two", {"Two": b"2" * 2000, "Docs/Two.txt": b"d"})
        new = (two, "Programs/Two")

        def fake(config, existing, progress, credit=None):
            credit[new] = "cardpatch"
            return [new]

        config = self.job(package_keys=["cardpatch"], software_remove=["lha"])
        with mock.patch.object(builder, "_package_overlays", fake), \
                mock.patch.object(builder.emu68, "cache_dir",
                                  lambda: self.folder):
            builder.run_build(config, QUIET)
        with open(self.image, "rb") as handle:
            vol = self.volume(handle)
            self.assertIsNone(vol.find("Programs/One"))
            self.assertEqual(vol.read_file(vol.find("Mine")), b"mine")
            self.assertEqual(vol.read_file(vol.find("Programs/Two/Two")),
                             b"2" * 2000)
            record = installed.read(vol)
            self.assertEqual(list(record.packages), ["cardpatch"])
            text = vol.read_file(vol.find("S/User-Startup")).decode("latin-1")
            self.assertIn(";BEGIN pistorm:cardpatch", text)
            self.assertNotIn("pistorm:lha", text)
        self.assertEqual([p.name for p in self.folder.glob("software-journal*")],
                         [])
        with open(self.image, "r+b") as handle:
            writer = amigafs.ExistingWriter.open(handle, self.start, self.blocks)
            self.assertGreater(writer.free_blocks, 0)

    def test_a_second_add_changes_nothing(self):
        one = self.source("one", {"One": b"1" * 3000})
        pair = (one, "Programs/One")
        self.build([pair], {pair: "lha"}, ["lha"])
        before = self.image.read_bytes()
        with mock.patch.object(builder.emu68, "cache_dir", lambda: self.folder):
            builder.run_build(self.job(package_keys=["lha"]), QUIET)
        self.assertEqual(self.image.read_bytes(), before)

    def test_a_failure_leaves_the_card_as_it_was(self):
        one = self.source("one", {"One": b"1" * 3000})
        pair = (one, "Programs/One")
        self.build([pair], {pair: "lha"}, ["lha"])
        before = self.image.read_bytes()
        two = self.source("two", {"Two": b"2"})
        new = (two, "Programs/Two")

        def fake(config, existing, progress, credit=None):
            credit[new] = "cardpatch"
            return [new]

        with mock.patch.object(builder, "_package_overlays", fake), \
                mock.patch.object(builder.emu68, "cache_dir",
                                  lambda: self.folder), \
                mock.patch.object(software, "write_record",
                                  side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                builder.run_build(self.job(package_keys=["cardpatch"],
                                           software_remove=["lha"]), QUIET)
        self.same_where_it_matters(before)

    def same_where_it_matters(self, before):
        """Every block the drive held at the start is as it was."""
        import io
        free = amigafs.ExistingWriter.open(
            io.BytesIO(before), self.start, self.blocks)._free
        after = self.image.read_bytes()
        for block in range(self.blocks):
            if not free[block]:
                at = self.start + block * 512
                self.assertEqual(after[at:at + 512], before[at:at + 512],
                                 f"block {block}")
        self.assertEqual(after[:self.start], before[:self.start])


if __name__ == "__main__":
    unittest.main()
