"""bebboget as bebboget.lha lays it out."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import packages  # noqa: E402

#  What the archive holds that a card uses.
LAYOUT = {
    "bebboget/bebboget", "bebboget/bebboget040", "bebboget/bebboget00",
    "bebboget/installcerts", "bebboget/bebborand",
}


class Bebboget(unittest.TestCase):
    def setUp(self):
        self.pkg = packages.CATALOGUE_BY_KEY["bebboget"]

    def test_every_file_is_in_the_archive(self):
        paths = [inside for inside, _dest in self.pkg.download.items]
        paths += [inside for inside, _dest, _name in self.pkg.download.rename]
        for inside in paths:
            self.assertIn(inside, LAYOUT)

    def test_it_installs_the_040_build_as_bebboget(self):
        self.assertEqual(self.pkg.download.rename,
                         (("bebboget/bebboget040", "C", "bebboget"),))
        self.assertEqual(self.pkg.evidence, ("C/bebboget",))

    def test_it_needs_a_tcp_ip_stack_and_nothing_else(self):
        self.assertEqual(self.pkg.requires_role, (packages.ROLE_TCP_IP_STACK,))
        self.assertEqual(self.pkg.requires, ())


if __name__ == "__main__":
    unittest.main()
