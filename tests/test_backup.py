"""Backing a card up and writing it back, on image files."""
import lzma
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import imgsrc   # noqa: E402


class TheExpandedSizeOfAnXzFile(unittest.TestCase):
    def test_it_is_the_uncompressed_size_the_index_records(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "card.img.xz"
            with lzma.open(path, "wb") as handle:
                handle.write(bytes(3 * 1024 * 1024))
            self.assertEqual(imgsrc.inspect(path).expanded_size,
                             3 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
