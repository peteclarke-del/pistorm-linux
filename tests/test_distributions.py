"""Recognising a prepared system from the image a user points at."""
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (amigaos, amigafs, distributions,  # noqa: E402
                                 imgsrc, mbr, rdb)  # noqa: E402
from pistorm_imager.core.util import GIB, MIB  # noqa: E402


class TestIdentify(unittest.TestCase):
    def scratch(self) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="pistorm-dist-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        return folder

    def image_with_volume(self, label: str) -> Path:
        """A minimal Amiga drive whose boot volume carries ``label``."""
        path = self.scratch() / "system.hdf"
        geometry = rdb.Geometry()
        size = 40 * MIB
        table = rdb.Rdb(
            geometry=geometry,
            partitions=[rdb.Partition("SDH0", 1, 30, rdb.DOSTYPE_FFS_INTL,
                                      bootable=True)],
            filesystems=[],
            cylinders=(size // 512) // geometry.cyl_blocks)
        with open(path, "wb") as handle:
            handle.truncate(size)
            table.write(handle, 0)
        with open(path, "r+b") as handle:
            part = table.partitions[0]
            volume = amigaos.make_volume(handle, part.byte_offset(geometry),
                                         part.blocks(geometry), label,
                                         amigafs.DOSTYPE_FFS_INTL)
            volume.close()
        return path

    def card_with_volume(self, label: str) -> Path:
        """The same drive inside a whole-card image, as CaffeineOS ships."""
        drive = self.image_with_volume(label)
        path = self.scratch() / "card.img"
        offset = 1024 * 1024
        with open(path, "w+b") as card:
            card.truncate(offset)
            card.seek(offset)
            card.write(drive.read_bytes())
            mbr.write_table(card, [mbr.MbrPartition(
                0, 0, mbr.TYPE_AMIGA, offset // 512,
                drive.stat().st_size // 512)])
        return path

    def test_a_caffeineos_image_is_recognised_by_its_volume(self):
        found = distributions.identify(self.image_with_volume("CaffeineOS"))
        self.assertIsNotNone(found)
        self.assertEqual(found.key, "caffeineos")
        self.assertTrue(found.emu68_native)
        self.assertTrue(found.rtg_only)

    def test_the_match_ignores_case(self):
        found = distributions.identify(self.image_with_volume("caffeineos"))
        self.assertIsNotNone(found)

    def test_an_unknown_system_is_not_guessed_at(self):
        self.assertIsNone(distributions.identify(self.image_with_volume("Workbench")))

    def test_a_file_with_no_amiga_drive_identifies_as_nothing(self):
        path = self.scratch() / "empty.img"
        path.write_bytes(b"\0" * 8192)
        self.assertIsNone(distributions.identify(path))

    def test_the_description_warns_about_a_card_that_is_too_small(self):
        found = distributions.CATALOGUE_BY_KEY["caffeineos"]
        big = distributions.describe(found, 128 * GIB)
        small = distributions.describe(found, 16 * GIB)
        self.assertFalse(any("smaller than" in line for line in big))
        self.assertTrue(any("smaller than" in line for line in small))

    def test_every_entry_says_where_to_get_it(self):
        for distribution in distributions.CATALOGUE:
            self.assertTrue(distribution.home.startswith("http"),
                            distribution.key)
            self.assertTrue(distribution.summary, distribution.key)

    def zipped(self, member: str, source: Path | None = None) -> Path:
        path = self.scratch() / "download.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            if source is None:
                archive.writestr(member, "read me")
            else:
                archive.write(source, member)
        return path

    def test_a_caffeineos_card_is_recognised_inside_its_partition_table(self):
        found = distributions.identify(self.card_with_volume("CaffeineOS"))
        self.assertIsNotNone(found)

    def test_a_zipped_caffeineos_image_is_recognised(self):
        archive = self.zipped("CaffeineOS/Storm.img",
                              self.card_with_volume("CaffeineOS"))
        found = distributions.identify(archive, self.scratch())
        self.assertIsNotNone(found)
        self.assertEqual(found.key, "caffeineos")

    def test_unpacking_is_reused_and_keeps_one_image(self):
        archive = self.zipped("a.img", self.image_with_volume("CaffeineOS"))
        folder = self.scratch()
        distributions.identify(archive, folder)
        first = {p: p.stat().st_mtime_ns for p in folder.iterdir()}
        distributions.identify(archive, folder)
        self.assertEqual(first, {p: p.stat().st_mtime_ns
                                 for p in folder.iterdir()})
        other = self.zipped("b.img", self.image_with_volume("Workbench"))
        distributions.identify(other, folder)
        self.assertEqual(len(list(folder.iterdir())), 1)

    def test_a_zip_with_no_image_says_so(self):
        archive = self.zipped("readme.txt")
        with self.assertRaisesRegex(RuntimeError, "holds no disk image"):
            imgsrc.inspect(archive)

    def test_a_zip_is_refused_when_there_is_no_room_to_unpack_it(self):
        archive = self.zipped("a.img", self.image_with_volume("CaffeineOS"))
        free = type("U", (), {"free": 1024})()
        with mock.patch.object(imgsrc.shutil, "disk_usage",
                               return_value=free):
            with self.assertRaisesRegex(RuntimeError, "free in"):
                distributions.identify(archive, self.scratch())

    def test_the_download_page_is_data(self):
        found = distributions.CATALOGUE_BY_KEY["caffeineos"]
        self.assertTrue(found.download_url.startswith("https://"))
        self.assertIn(found, distributions.downloadable())
        self.assertNotIn(distributions.CATALOGUE_BY_KEY["pimiga"],
                         distributions.downloadable())

    def test_the_machines_it_is_made_for(self):
        found = distributions.CATALOGUE_BY_KEY["caffeineos"]
        self.assertIsNone(distributions.unsuitable(
            found, "a1200", "Amiga 1200", True))
        self.assertIn("not the Amiga 1000", distributions.unsuitable(
            found, "a1000", "Amiga 1000", True))
        self.assertIn("PiStorm", distributions.unsuitable(
            found, "a1200", "Amiga 1200", False))

    def test_the_wrong_image_is_named_as_such(self):
        found = distributions.CATALOGUE_BY_KEY["caffeineos"]
        pimiga = distributions.CATALOGUE_BY_KEY["pimiga"]
        self.assertIsNone(distributions.mismatch(found, found))
        self.assertIn("not CaffeineOS", distributions.mismatch(found, None))
        self.assertIn("is PiMiga, not CaffeineOS",
                      distributions.mismatch(found, pimiga))


if __name__ == "__main__":
    unittest.main(verbosity=2)
