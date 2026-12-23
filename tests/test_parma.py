"""parma: the IDE drive settings tool."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402


class Parma(unittest.TestCase):
    def setUp(self):
        self.pkg = packages.CATALOGUE_BY_KEY["parma"]

    def test_it_is_the_one_binary_in_c(self):
        self.assertEqual(self.pkg.download.url,
                         "https://aminet.net/disk/misc/parma.lha")
        self.assertEqual(self.pkg.download.items, (("parma/parma", "C"),))
        self.assertEqual(self.pkg.evidence, ("C/parma",))

    def test_it_is_off_by_default_and_needs_nothing(self):
        self.assertFalse(self.pkg.default)
        self.assertEqual(self.pkg.requires, ())
        self.assertEqual(packages.expand(["parma"]), ["parma"])


if __name__ == "__main__":
    unittest.main()
