"""Backing a card up and writing it back, on image files."""
import lzma
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import devices, imgsrc   # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
