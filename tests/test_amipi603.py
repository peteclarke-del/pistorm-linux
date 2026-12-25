"""AmiPi603: gating, refusals, the card maker's command, and the build route.

No network and no pip: the card maker is a small script standing in for the
real one, run through the real launcher and subprocess path.
"""
from __future__ import annotations

import dataclasses
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (amipi603, builder, devices, emu68,   # noqa: E402
                                 jobs, plan)
from pistorm_imager.core.util import MIB, Cancelled, Progress         # noqa: E402

FAKE_MKCARD = '''
import sys
from pathlib import Path

def main(argv, wifi=None):
    print("args:", " ".join(argv))
    out = Path(argv[argv.index("--output") + 1])
    if "--fail" in argv:
        print("Image build failed: nothing to do", file=sys.stderr)
        sys.exit(1)
    print("making the image")
    out.write_bytes(b"CARD" + repr(wifi).encode() + b"\\0" * 4096)
    print("Created image:", out.name)
'''


class Log(Progress):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []
        self.steps: list[str] = []
        self.on_log = self.lines.append
        self.on_step = self.steps.append


def make_config(tmp: Path, **changes) -> builder.BuildConfig:
    iso, rom = tmp / "os4.iso", tmp / "kick.rom"
    iso.write_bytes(b"x")
    rom.write_bytes(b"\0" * amipi603.KICKSTART_SIZE)
    values = dict(
        mode=builder.BuildMode.AMIPI603, target=str(tmp / "out.img"),
        machine_key="a1200", variant="pistorm32lite", pi_model="pi4",
        install_emu68=False, amipi603_iso=str(iso), kickstart_path=str(rom))
    values.update(changes)
    return builder.BuildConfig(**values)


def classic_disc(folder: Path) -> Path:
    """A small ISO with the paths the Classic FE disc has."""
    tree = folder / "tree"
    for path in amipi603.DISC_PATHS:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_bytes(b"x")
    iso = folder / "disc.iso"
    subprocess.run(["genisoimage", "-quiet", "-R", "-o", str(iso),
                    str(tree)], check=True)
    return iso


class Gating(unittest.TestCase):
    def test_offered_for_an_a1200_pistorm32lite_and_pi4(self):
        self.assertEqual(amipi603.unavailable(
            "a1200", "pistorm32lite", "pi4"), [])

    def test_each_other_machine_board_and_pi_says_why(self):
        for args, word in (
                (("a500", "pistorm", "pi4"), "Amiga 1200"),
                (("a1200", "pistorm", "pi4"), "PiStorm32-lite"),
                (("a1200", "pistorm32lite", "pi3"), "Raspberry Pi 4"),
                (("a1200", "pistorm32lite", ""), "not stated"),
                (("a1200", "pistorm32lite", "cm4"), "Compute Module")):
            with self.subTest(args):
                reasons = amipi603.unavailable(*args)
                self.assertTrue(any(word in r for r in reasons), reasons)

    def test_the_build_refuses_hardware_that_is_not_offered(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(Path(tmp), pi_model="cm4")
            self.assertTrue(any("Compute Module" in p
                                for p in config.validate()))


class Refusals(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def problems(self, **changes):
        return amipi603.config_problems(make_config(self.dir, **changes))

    def test_a_card_of_the_imagers_own_is_refused_with_a_sentence(self):
        for changes, word in (
                ({"package_keys": ["x"]}, "packages"),
                ({"boot_addons": ["x"]}, "add-ons"),
                ({"os_cd": "/x.iso"}, "3.x disc"),
                ({"kernel_key": "k"}, "kernel"),
                ({"famios_licence_accepted": True}, "FamiOS"),
                ({"installers": "first-boot"}, "installer"),
                ({"drives_target": "/x"}, "second target")):
            with self.subTest(changes):
                self.assertTrue(any(word in p for p in
                                    self.problems(**changes)),
                                self.problems(**changes))

    def test_missing_inputs_are_named(self):
        self.assertTrue(any("ISO" in p for p in
                            self.problems(amipi603_iso="")))
        self.assertTrue(any("Kickstart" in p for p in
                            self.problems(kickstart_path="")))
        self.assertTrue(any("not found" in p for p in self.problems(
            amipi603_updates=["/none.lha"])))

    def test_a_kickstart_must_be_512k(self):
        small = self.dir / "small.rom"
        small.write_bytes(b"\0" * 1024)
        self.assertTrue(any("512 KB" in p for p in
                            self.problems(kickstart_path=str(small))))

    def test_the_disc_must_be_an_iso_and_the_classic_disc(self):
        self.assertTrue(any("ISO 9660" in p for p in
                            self.problems()))
        if not shutil.which("genisoimage"):
            self.skipTest("genisoimage is not installed")
        other = self.dir / "other"
        other.mkdir()
        (other / "file").write_bytes(b"x")
        iso = self.dir / "other.iso"
        subprocess.run(["genisoimage", "-quiet", "-o", str(iso),
                        str(other)], check=True)
        self.assertTrue(any("Classic" in p for p in
                            self.problems(amipi603_iso=str(iso))))
        good = classic_disc(self.dir)
        self.assertEqual(self.problems(amipi603_iso=str(good)), [])

    def test_wifi_needs_credentials_and_ethernet_takes_none(self):
        self.assertTrue(any("network name and a password" in p for p in
                            self.problems(amipi603_network="wifi")))
        self.assertTrue(any("commas" in p for p in self.problems(
            amipi603_network="wifi", wifi_ssid="a,b",
            wifi_password="password1")))
        self.assertTrue(any("ethernet" in p for p in
                            self.problems(wifi_ssid="x")))

    def test_sizes(self):
        self.assertEqual(amipi603.fitted_sizes(None, 0, 0), (2048, 0))
        self.assertEqual(amipi603.fitted_sizes(None, 4000, 512), (4000, 512))
        card = 8 * 1024 * MIB
        system, work = amipi603.fitted_sizes(card, 0, 1024)
        self.assertEqual(work, 1024)
        self.assertLessEqual((128 + system + work) * MIB, card)
        self.assertEqual(amipi603.size_problems(card, 0, 1024), [])
        self.assertTrue(amipi603.size_problems(card, 9000, 0))
        self.assertTrue(amipi603.size_problems(None, 10, 0))
        self.assertTrue(amipi603.size_problems(None, 2048, 8))
        self.assertTrue(amipi603.size_problems(None, 128000, 100))
        self.assertTrue(amipi603.size_problems(150 * MIB, 0, 0))

    def test_the_console_is_warned_about(self):
        config = make_config(self.dir, amipi603_console=True)
        said = config.concerns()
        self.assertTrue(any("no password" in c for c in said))
        self.assertTrue(any("not share" in c for c in said))


class Argv(unittest.TestCase):
    def tools(self, offline=False):
        return amipi603.Tools(
            Path("/v/bin/python"), Path("/l/launch.py"), Path("/s/mkcard"),
            Path("/a/AmiPi603-0.3.1-pal"), Path("/c/firmware"), offline,
            "v0.3.1", "aa" * 32, "bb" * 32)

    def test_the_command_for_a_plain_card(self):
        argv = amipi603.card_maker_argv(
            self.tools(), amipi603.Options("/d/os4.iso", "/d/kick.rom"),
            Path("/w/card.img"))
        self.assertEqual(argv, [
            "/v/bin/python", "-I", "-u", "/l/launch.py", "/s/mkcard",
            "--iso", "/d/os4.iso", "--kickstart", "/d/kick.rom",
            "--artifacts", "/a/AmiPi603-0.3.1-pal",
            "--output", "/w/card.img", "--firmware-dir", "/c/firmware",
            "--system-mb", "2048", "--network", "ethernet"])

    def test_the_command_with_everything_chosen(self):
        argv = amipi603.card_maker_argv(
            self.tools(offline=True), amipi603.Options(
                "/d/os4.iso", "/d/kick.rom", "ntsc", 4000, 512, "wifi",
                True, ("/u/one.lha", "/u/two.lha"), ("home", "secret99")),
            Path("/w/card.img"))
        self.assertEqual(argv, [
            "/v/bin/python", "-I", "-u", "/l/launch.py", "/s/mkcard",
            "--wifi-stdin",
            "--iso", "/d/os4.iso", "--kickstart", "/d/kick.rom",
            "--artifacts", "/a/AmiPi603-0.3.1-pal",
            "--output", "/w/card.img", "--firmware-dir", "/c/firmware",
            "--offline", "--update", "/u/one.lha", "--update", "/u/two.lha",
            "--system-mb", "4000", "--install-mb", "512",
            "--network", "wifi", "--console"])
        self.assertNotIn("secret99", " ".join(argv))




if __name__ == "__main__":
    unittest.main()
