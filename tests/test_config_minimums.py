"""A package that needs a config.txt setting at a minimum raises it."""
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (bootcfg, builder, machines,        # noqa: E402
                                 packages)


class Quiet:
    def log(self, *_a):
        pass

    step = fraction = log

    def check_cancelled(self):
        pass


class Card:
    """Just enough of a FAT partition to take the boot files."""

    def __init__(self, files=None):
        self.files = dict(files or {})

    def write_bytes(self, name, data):
        self.files[name] = data

    def read_bytes(self, name):
        return self.files[name]

    def flush(self):
        pass

    def exists(self, name):
        return name in self.files

    def remove(self, name):
        self.files.pop(name, None)


NEEDY = packages.Package("needy", "Needy", "Wants a larger setting.",
                         config_minimums=(("gpu_mem", 64),))


def with_minimum():
    return NEEDY.key


class Minimums(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(packages.CATALOGUE_BY_KEY, {NEEDY.key: NEEDY})
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_largest_minimum_wins(self):
        key = with_minimum()
        setting, smallest = NEEDY.config_minimums[0]
        self.assertEqual(packages.config_minimums([key])[setting], smallest)
        self.assertEqual(packages.config_minimums(["no-such-package"]), {})

    def written(self, existing, keys, **options):
        card = Card({"config.txt": existing.encode()})
        config = builder.BuildConfig(
            package_keys=keys, boot_options=bootcfg.BootOptions(**options))
        builder._populate_boot(card, config, [], None, Quiet())
        return card.files["config.txt"].decode()

    def test_a_missing_or_low_setting_is_raised(self):
        key = with_minimum()
        setting, smallest = NEEDY.config_minimums[0]
        for before in ("", f"{setting}=16\n", f"#{setting}=16\n"):
            text = self.written(before, [key])
            self.assertIn(f"{setting}={smallest}", text.splitlines(), before)

    def test_a_setting_at_or_above_it_is_kept(self):
        key = with_minimum()
        setting, smallest = NEEDY.config_minimums[0]
        text = self.written(f"{setting}={smallest * 2}\n", [key])
        self.assertIn(f"{setting}={smallest * 2}", text.splitlines())

    def test_an_option_below_the_minimum_is_raised(self):
        key = with_minimum()
        setting, smallest = NEEDY.config_minimums[0]
        text = self.written("", [key], **{setting: smallest // 2})
        self.assertIn(f"{setting}={smallest}", text.splitlines())

    def test_nothing_chosen_changes_nothing(self):
        key = with_minimum()
        setting, _ = NEEDY.config_minimums[0]
        self.assertNotIn(setting, self.written("", []))

    def test_a_package_that_does_not_suit_the_processor_raises_nothing(self):
        config = builder.BuildConfig(package_keys=["mintvid"])
        for cpu, raised in ((machines.Cpu.M68020, False),
                            (machines.Cpu.M68040, True)):
            with mock.patch.object(builder.BuildConfig, "cpu",
                                   return_value=cpu):
                self.assertEqual("gpu_mem" in config.config_minimums(),
                                 raised, cpu)


if __name__ == "__main__":
    unittest.main()
