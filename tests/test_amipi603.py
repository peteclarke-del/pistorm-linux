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

    def test_every_setting_of_the_imagers_own_card_is_refused(self):
        base = builder.BuildConfig()
        kept = amipi603._KEPT
        foreign = [f.name for f in dataclasses.fields(base)
                   if f.name not in kept
                   and not f.name.startswith("amipi603_")]
        self.assertGreater(len(foreign), 40)
        for name in foreign:
            current = getattr(base, name)
            if isinstance(current, bool):
                value = not current
            elif isinstance(current, int):
                value = current + 1
            elif isinstance(current, str):
                value = "x"
            elif isinstance(current, list):
                value = ["x"]
            elif name == "os_cd_options":
                value = ["x"]
            else:
                value = object()
            with self.subTest(name):
                self.assertTrue(self.problems(**{name: value}),
                                f"{name} was ignored")

    def test_the_window_can_put_the_settings_back(self):
        config = make_config(self.dir, usb_port="x", chip_ram=2, net_mode="static",
                             accelerator="x", package_keys=["a"])
        self.assertTrue(amipi603.config_problems(config))
        clean = amipi603.without_own_settings(config)
        self.assertEqual([p for p in amipi603.config_problems(clean)
                          if "ISO 9660" not in p], [])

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


class FakeCardMaker(unittest.TestCase):
    """The real launcher and subprocess path, with a stand-in card maker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.folder = self.dir / "mkcard"
        self.folder.mkdir()
        (self.folder / "amipi603-mkcard.py").write_text(FAKE_MKCARD)
        self.tools = amipi603.Tools(
            Path(sys.executable), amipi603.launcher_path(), self.folder,
            self.dir / "art", self.dir / "fw", False, "v9.9.9",
            "cc" * 32, "dd" * 32)

    def run_maker(self, options, work=None):
        work = work or self.dir / "work"
        work.mkdir()
        log = Log()
        try:
            image = amipi603.make_image(self.tools, options, work, log)
        except Exception:
            self.log = log
            raise
        self.log = log
        return image

    def test_output_is_streamed_and_the_image_is_found(self):
        image = self.run_maker(amipi603.Options("/i.iso", "/k.rom"))
        self.assertTrue(image.read_bytes().startswith(b"CARD"))
        text = "\n".join(self.log.lines)
        self.assertIn("making the image", text)
        self.assertIn("Created image: card.img", text)
        self.assertTrue(self.log.steps)

    def test_a_failing_card_maker_reports_what_it_said(self):
        self.tools.folder.joinpath("amipi603-mkcard.py").write_text(
            FAKE_MKCARD.replace('"--fail" in argv', "True"))
        with self.assertRaises(amipi603.AmiPiError) as caught:
            self.run_maker(amipi603.Options("/i.iso", "/k.rom"))
        self.assertIn("status 1", str(caught.exception))
        self.assertIn("nothing to do", str(caught.exception))
        self.assertIn("nothing to do", "\n".join(self.log.lines))

    def test_no_image_is_an_error(self):
        self.tools.folder.joinpath("amipi603-mkcard.py").write_text(
            "def main(argv, wifi=None):\n    print('ok')\n")
        with self.assertRaises(amipi603.AmiPiError):
            self.run_maker(amipi603.Options("/i.iso", "/k.rom"))

    def test_wifi_reaches_the_card_maker_by_stdin_and_stays_out_of_the_log(
            self):
        image = self.run_maker(amipi603.Options(
            "/i.iso", "/k.rom", network="wifi",
            wifi=("home", "secret99")))
        self.assertIn(b"('home', 'secret99')", image.read_bytes())
        self.assertNotIn("secret99", "\n".join(self.log.lines))

    def test_cancelling_stops_it(self):
        self.tools.folder.joinpath("amipi603-mkcard.py").write_text(
            "import time\ndef main(argv, wifi=None):\n"
            "    print('start', flush=True)\n    time.sleep(30)\n")
        work = self.dir / "work"
        work.mkdir()
        log = Log()
        log.cancelled = lambda: any("start" in l for l in log.lines)
        with self.assertRaises(Cancelled):
            amipi603.make_image(self.tools, amipi603.Options(
                "/i.iso", "/k.rom"), work, log)

    def test_root_is_not_the_user_the_card_maker_runs_as(self):
        with mock.patch("os.geteuid", return_value=0), \
                mock.patch.dict("os.environ", {}, clear=False):
            for name in ("PKEXEC_UID", "SUDO_UID"):
                import os
                os.environ.pop(name, None)
            with self.assertRaises(amipi603.AmiPiError):
                amipi603._drop()


class Environment(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir="/home/pclarke/tmp/amipi603"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.folder = self.dir / "mkcard"
        self.folder.mkdir()
        (self.folder / "requirements.txt").write_text(
            "amitools==0.10.0\npyfatfs==1.1.0  # fat\n")
        self.base = self.dir / "base"
        self.base.mkdir()

    def test_a_missing_venv_module_names_the_package(self):
        broken = self.dir / "py"
        broken.write_text("#!/bin/sh\necho 'ensurepip is not available'\n"
                          "exit 1\n")
        broken.chmod(0o755)
        with self.assertRaises(amipi603.AmiPiError) as caught:
            amipi603.ensure_venv(self.folder, self.base, Log(), str(broken))
        self.assertIn("python3-venv", str(caught.exception))

    def test_a_failed_pip_names_the_network_and_packages(self):
        fake = self.dir / "py"
        fake.write_text(
            "#!/bin/sh\ncase \"$*\" in\n*venv*) for d; do :; done; "
            "mkdir -p \"$d/bin\"; cp \"$0\" \"$d/bin/python\";;\n"
            "*pip*) echo 'no route to host'; exit 1;;\nesac\n")
        fake.chmod(0o755)
        with self.assertRaises(amipi603.AmiPiError) as caught:
            amipi603.ensure_venv(self.folder, self.base, Log(), str(fake))
        text = str(caught.exception)
        self.assertIn("network", text)
        self.assertIn("amitools==0.10.0, pyfatfs==1.1.0", text)


class Build(unittest.TestCase):
    """The route from the build to the card or the output file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        folder = self.dir / "mkcard"
        folder.mkdir()
        (folder / "amipi603-mkcard.py").write_text(FAKE_MKCARD)
        self.tools = amipi603.Tools(
            Path(sys.executable), amipi603.launcher_path(), folder,
            self.dir / "art", self.dir / "fw", True, "v9.9.9",
            "cc" * 32, "dd" * 32)
        cache = self.dir / "cache"
        cache.mkdir()
        patcher = mock.patch.object(emu68, "cache_dir", lambda: cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(amipi603, "iso_problems",
                                    lambda path: [])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(amipi603, "prepare_tools",
                                    lambda *a, **k: self.tools)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_image_file_is_kept_as_the_output(self):
        config = make_config(self.dir)
        log = Log()
        builder.run_build(config, log)
        out = Path(config.target)
        self.assertTrue(out.read_bytes().startswith(b"CARD"))
        text = "\n".join(log.lines)
        self.assertIn("AmiPi603 v9.9.9", text)
        self.assertIn("cc" * 32, text)
        self.assertIn("dd" * 32, text)
        self.assertIn("preview", text)
        self.assertIn("not share", text)
        self.assertEqual(list((self.dir / "cache" / "amipi603").glob(
            "work-*")), [])

    def test_too_little_free_space_stops_before_the_card_maker(self):
        usage = shutil._ntuple_diskusage(10 * MIB, 9 * MIB, MIB)
        with mock.patch("shutil.disk_usage", return_value=usage):
            with self.assertRaises(RuntimeError) as caught:
                builder.run_build(make_config(self.dir), Log())
        self.assertIn("free", str(caught.exception))
        self.assertFalse(Path(self.dir / "out.img").exists())

    def test_a_card_gets_the_image_through_the_card_writer(self):
        card = self.dir / "card"
        card.write_bytes(b"\xff" * 65536)
        config = make_config(self.dir, target=str(card),
                             target_is_device=True)
        with mock.patch.object(devices, "device_size",
                               return_value=64 * MIB), \
                mock.patch.object(devices, "claim_for_writing"), \
                mock.patch.object(devices, "reread_partition_table") as reread:
            with mock.patch.object(builder, "_run_amipi603",
                                   wraps=builder._run_amipi603):
                with mock.patch.object(amipi603, "size_problems",
                                       return_value=[]):
                    builder.run_build(config, Log())
        self.assertTrue(card.read_bytes().startswith(b"CARD"))
        reread.assert_called_once()

    def test_an_image_bigger_than_the_card_is_refused_before_writing(self):
        card = self.dir / "card"
        card.write_bytes(b"\xff" * 65536)
        image = self.dir / "big.img"
        image.write_bytes(b"x" * 100000)
        config = make_config(self.dir, target=str(card),
                             target_is_device=True)
        with mock.patch.object(devices, "device_size", return_value=65536):
            with self.assertRaises(RuntimeError):
                builder._hand_over_image(config, image, Log())
        self.assertEqual(card.read_bytes(), b"\xff" * 65536)

    def test_a_refused_build_makes_nothing(self):
        config = make_config(self.dir, pi_model="pi3")
        with self.assertRaises(RuntimeError):
            builder.run_build(config, Log())
        self.assertFalse(Path(config.target).exists())


class Saved(unittest.TestCase):
    def test_the_settings_round_trip_and_the_password_is_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(
                Path(tmp), amipi603_tag="v0.3.1", amipi603_video="ntsc",
                amipi603_updates=["/u/a.lha"], amipi603_system_mb=3000,
                amipi603_work_mb=256, amipi603_network="wifi",
                amipi603_console=True, wifi_ssid="home",
                wifi_password="secret99")
            data = jobs.to_dict(config)
            self.assertNotIn("secret99", json.dumps(data))
            again = jobs.from_dict(data)
            self.assertEqual(dataclasses.replace(again, wifi_password=""),
                             dataclasses.replace(config, wifi_password=""))
            self.assertIs(again.task, builder.Task.AMIPI603)
            private = jobs.from_dict(jobs.to_dict(config, secrets=True))
            self.assertEqual(private.wifi_password, "secret99")

    def test_the_paths_are_marked_as_local(self):
        local = {f.name for f in dataclasses.fields(builder.BuildConfig)
                 if "local" in f.metadata}
        self.assertTrue({"amipi603_iso", "amipi603_updates",
                         "kickstart_path"} <= local)

    def test_the_task_is_its_own(self):
        config = builder.Task.AMIPI603.shape(builder.BuildConfig())
        self.assertIs(config.mode, builder.BuildMode.AMIPI603)
        self.assertFalse(config.install_emu68)


class Plan(unittest.TestCase):
    def test_the_dry_run_shows_the_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(Path(tmp), amipi603_updates=["/u/a.lha"],
                                 amipi603_work_mb=512)
            with mock.patch.object(amipi603, "iso_problems",
                                   lambda path: []):
                text = plan.build_plan(config).text()
        for word in ("AmigaOS 4.1 FE via AmiPi603 (preview)", "MPL-2.0",
                     "DH0", "DH1", "a.lha", "not share",
                     "first build needs the network", "PAL"):
            self.assertIn(word, text)
        self.assertNotIn("Packages", text)


class Fetching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_release_assets_carry_the_published_checksums(self):
        releases = amipi603.parse_releases([
            {"tag_name": "v0.3.1", "prerelease": True,
             "published_at": "2026-12-22T23:38:22Z", "assets": [
                 {"name": "AmiPi603-0.3.1-pal.zip", "size": 5,
                  "browser_download_url": "https://x/pal.zip",
                  "digest": "sha256:" + "ab" * 32}]},
            {"tag_name": "v0.0.1", "draft": True, "assets": []}])
        self.assertEqual([r.tag for r in releases], ["v0.3.1"])
        release = releases[0]
        asset = release.assets[amipi603.artifacts_name(release, "pal")]
        self.assertEqual(asset.sha256, "ab" * 32)
        self.assertEqual(amipi603.Release.from_json(release.to_json()),
                         release)

    def test_a_rate_limited_listing_without_a_cache_says_so(self):
        error = urllib.error.HTTPError("u", 403, "rate limit", {}, None)
        cache = self.dir / "c"
        cache.mkdir()
        with mock.patch.object(emu68, "cache_dir", lambda: cache), \
                mock.patch.object(amipi603, "fetch_releases",
                                  side_effect=error):
            with self.assertRaises(amipi603.AmiPiError) as caught:
                amipi603.resolve_release("", Log())
        self.assertIn("network", str(caught.exception))

    def test_a_cached_release_is_used_when_the_listing_fails(self):
        cache = self.dir / "c"
        (cache / "amipi603" / "v0.3.1").mkdir(parents=True)
        release = amipi603.Release("v0.3.1", True, "2026-12-22", {})
        (cache / "amipi603" / "v0.3.1" / "release.json").write_text(
            json.dumps(release.to_json()))
        with mock.patch.object(emu68, "cache_dir", lambda: cache), \
                mock.patch.object(amipi603, "fetch_releases",
                                  side_effect=OSError("offline")):
            self.assertEqual(amipi603.resolve_release("", Log()), release)

    def test_a_download_is_checked_against_its_checksum_and_cached(self):
        source = self.dir / "src.bin"
        source.write_bytes(b"hello")
        good = amipi603.sha256_of(source)
        target = self.dir / "got.bin"
        self.assertEqual(amipi603.fetch_file(
            source.as_uri(), target, 5, good, Log()), good)
        source.write_bytes(b"HELLO")           #  the cached copy is reused
        self.assertEqual(amipi603.fetch_file(
            source.as_uri(), target, 5, good, Log()), good)
        other = self.dir / "other.bin"
        with self.assertRaises(amipi603.AmiPiError):
            amipi603.fetch_file(source.as_uri(), other, 5, good, Log())
        self.assertFalse(other.exists())
        self.assertFalse(other.with_suffix(".bin.part").exists())

    def test_an_unsafe_zip_is_refused(self):
        archive = self.dir / "bad.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("../evil", "x")
        into = self.dir / "into"
        into.mkdir()
        with self.assertRaises(amipi603.AmiPiError):
            amipi603.unpack_zip(archive, into)
        self.assertFalse((self.dir / "evil").exists())

    def test_an_unsafe_source_archive_is_refused(self):
        archive = self.dir / "bad.tar.gz"
        with tarfile.open(archive, "w:gz") as t:
            info = tarfile.TarInfo("root/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            t.addfile(info)
        into = self.dir / "into"
        into.mkdir()
        with self.assertRaises(amipi603.AmiPiError):
            amipi603.unpack_source(archive, into)

    def test_the_card_makers_folder_is_found_in_the_source(self):
        archive = self.dir / "src.tar.gz"
        with tarfile.open(archive, "w:gz") as t:
            for name in ("amipi603-mkcard.py", "requirements.txt",
                         "firmware-pins.json"):
                data = b"x"
                info = tarfile.TarInfo(f"AmiPi603-1/tools/mkcard/{name}")
                info.size = 1
                t.addfile(info, io.BytesIO(data))
        into = self.dir / "into"
        into.mkdir()
        folder = amipi603.unpack_source(archive, into)
        self.assertEqual(folder.name, "mkcard")

    def test_the_firmware_is_offline_once_complete(self):
        folder, firmware = self.dir / "m", self.dir / "fw"
        folder.mkdir()
        firmware.mkdir()
        (folder / "firmware-pins.json").write_text(json.dumps(
            {"boot": {"a": {}}, "wifi": {"b": {}}}))
        self.assertFalse(amipi603.firmware_complete(folder, firmware))
        (firmware / "a").write_bytes(b"1")
        (firmware / "b").write_bytes(b"1")
        self.assertTrue(amipi603.firmware_complete(folder, firmware))


if __name__ == "__main__":
    unittest.main()
