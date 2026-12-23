"""The RTG driver chosen as a package is the one that stays on the card."""
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (builder, compat, machines,   # noqa: E402
                                 packages)
from pistorm_imager.core.util import Progress                # noqa: E402

QUIET = Progress()


class Target:
    def __init__(self):
        self.written = []

    def makedirs(self, path):
        return path

    def write_file(self, folder, name, data, check_existing=True):
        self.written.append((folder, name, data))


class TheDriverAsAPackage(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.scratch, True)
        patch = unittest.mock.patch.object(
            packages, "cache_dir", lambda: self.scratch)
        patch.start()
        self.addCleanup(patch.stop)

    def test_it_is_a_single_file_asked_for_by_name_and_off_by_default(self):
        package = packages.CATALOGUE_BY_KEY["videocore15"]
        self.assertTrue(package.download.plain)
        self.assertFalse(package.default)
        self.assertEqual(package.min_emu68, (1, 1, 0))
        machine = machines.MACHINES[0]
        for tag, suits in (("v1.0.7", False), ("v1.1.0-beta.1", True)):
            self.assertEqual(
                package.suits(machine.chipset, machines.Display.RTG_HDMI,
                              pi=machines.Pi.PI4, emu68_tag=tag, emu68=True),
                suits, tag)

    def test_the_downloaded_file_is_placed_in_the_picasso_drawer(self):
        package = packages.CATALOGUE_BY_KEY["videocore15"]
        card = self.scratch / "VideoCore.card"
        card.write_bytes(b"card 1.5")
        with unittest.mock.patch.object(
                packages, "download_archive", lambda *a, **k: card):
            placed = packages.fetch(package, QUIET)
        self.assertEqual(len(placed), 1)
        source, destination = placed[0]
        self.assertEqual(destination, "Libs/Picasso96")
        self.assertEqual(Path(source).read_bytes(), b"card 1.5")

    def test_the_build_does_not_write_the_releases_card_over_it(self):
        for supplied, writes in ((False, 1), (True, 0)):
            fixer = compat.Compatibility(QUIET)
            fixer.expect_picasso()
            if supplied:
                fixer.expect_card()
            target = Target()
            with unittest.mock.patch.object(
                    compat, "fetch_videocore_card",
                    lambda *a, **k: b"release card"):
                fixer._finish_rtg(target, QUIET)
            cards = [w for w in target.written if w[1] == compat.EMU68_CARD]
            self.assertEqual(len(cards), writes, supplied)


class TheCardIsExpectedOnlyWhenItWasFetched(unittest.TestCase):
    def _expects(self, resolved):
        config = builder.BuildConfig(package_keys=["videocore15"])
        software = unittest.mock.Mock(resolved=resolved, moves={})
        with unittest.mock.patch.object(
                builder.BuildConfig, "installed_package_keys",
                return_value=["videocore15"]), \
                unittest.mock.patch.object(
                    builder, "_software", lambda *a: software), \
                unittest.mock.patch.object(builder, "_homes",
                                           lambda *a: {}):
            fixer = builder._make_fixer(config, QUIET)
        return fixer._card_supplied

    def test_a_failed_download_leaves_the_releases_own_card_in_place(self):
        self.assertFalse(self._expects([]))

    def test_a_fetched_card_is_the_one_that_stays(self):
        self.assertTrue(self._expects(
            [("/cache/VideoCore.card", "Libs/Picasso96")]))


if __name__ == "__main__":
    unittest.main()
