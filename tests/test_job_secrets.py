"""The WiFi password is not kept in a saved job or session."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import contextlib
import io

from pistorm_imager import cli                  # noqa: E402
from pistorm_imager.core import builder, jobs, jobshare   # noqa: E402


def config():
    return builder.BuildConfig(target="/tmp/x.img", wifi_ssid="Amiga",
                               wifi_password="hunter2")


class SavedJobsHoldNoPassword(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_a_saved_job_leaves_it_out(self):
        path = jobs.save(config(), self.dir / "job.json")
        self.assertNotIn("hunter2", path.read_text())
        loaded = jobs.load(path)
        self.assertEqual(loaded.wifi_ssid, "Amiga")
        self.assertEqual(loaded.wifi_password, "")

    def test_a_saved_session_leaves_it_out(self):
        path = jobs.save_session(config(), {"page": "wifi"}, self.dir / "s.json")
        self.assertNotIn("hunter2", path.read_text())
        loaded, state, _ = jobs.load_session(path)
        self.assertEqual((loaded.wifi_ssid, loaded.wifi_password),
                         ("Amiga", ""))
        self.assertEqual(state, {"page": "wifi"})

    def test_the_build_handoff_keeps_it(self):
        path = jobs.save(config(), self.dir / "job.json", secrets=True)
        self.assertEqual(json.loads(path.read_text())["config"]
                         ["wifi_password"], "hunter2")
        self.assertEqual(jobs.load(path).wifi_password, "hunter2")

    def test_a_job_loaded_without_it_is_asked_for_it_at_review(self):
        loaded = jobs.load(jobs.save(config(), self.dir / "job.json"))
        self.assertIn("A WiFi network was given without a password.",
                      loaded.validate())

    def test_an_older_job_that_holds_one_still_loads_it(self):
        payload = jobs.to_dict(config(), secrets=True)
        self.assertEqual(jobs.from_dict(payload).wifi_password, "hunter2")


def rich():
    return builder.BuildConfig(
        target="/dev/sdz", target_is_device=True,
        kickstart_path="/home/me/roms/kick.rom", kickstart_key="/home/me/rom.key",
        adf_folder="/home/me/adf", source_image="/home/me/donor.img",
        wifi_ssid="Amiga", wifi_password="hunter2",
        amiga_partitions=[builder.AmigaPartitionSpec(
            "DH0", None, "PFS3", True, 0, content_folder="/home/me/system",
            content_hdf="/home/me/sys.hdf", overlays=[("/home/me/x", "C")])])


class ExportingAJob(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "shared.json"

    def test_nothing_local_or_secret_is_left(self):
        jobshare.export(rich(), self.path)
        text = self.path.read_text()
        for leaked in ("/home/me", "/dev/sdz", "hunter2"):
            self.assertNotIn(leaked, text)
        loaded = jobs.load(self.path)
        self.assertEqual((loaded.target, loaded.target_is_device), ("", False))
        self.assertEqual(loaded.amiga_partitions[0].content_folder, "")
        self.assertEqual(loaded.amiga_partitions[0].overlays, [])

    def test_what_is_not_local_is_kept(self):
        jobshare.export(rich(), self.path)
        loaded = jobs.load(self.path)
        self.assertEqual(loaded.wifi_ssid, "Amiga")
        self.assertEqual(loaded.amiga_partitions[0].dostype, "PFS3")
        self.assertTrue(loaded.amiga_partitions[0].bootable)

    def test_it_lists_what_the_importer_must_supply(self):
        wanted = jobshare.export(rich(), self.path)
        for item in ("target card or image", "Kickstart file",
                     "folder of Workbench floppy images",
                     "card image to start from", "WiFi password",
                     "folder for DH0", "drive image for DH0"):
            self.assertIn(item, wanted)
        self.assertEqual(jobshare.needs_in(self.path), wanted)

    def test_a_job_with_nothing_local_needs_nothing(self):
        self.assertEqual(jobshare.needs(builder.BuildConfig()), [])

    def test_a_plain_job_lists_no_needs(self):
        jobs.save(config(), self.path)
        self.assertEqual(jobshare.needs_in(self.path), [])

    def test_no_path_field_is_overlooked(self):
        #  Any string setting named like a path must be handled or be known
        #  not to be local.
        import dataclasses
        looks_local = ("path", "folder", "dir", "image", "archive", "target",
                       "file", "iso", "binary")
        fine = {"wifi_ssid", "kickstart_name", "net_hostname", "volume_name",
                "amiga_volume_name", "variant", "release_tag", "kernel_key",
                "machine_key", "package_chipset", "package_display"}
        for f in dataclasses.fields(builder.BuildConfig):
            if f.name in fine or f.name in jobshare.local_fields():
                continue
            if "str" in str(f.type) and any(w in f.name for w in looks_local):
                self.fail(f"{f.name} may hold a local path")

    def test_the_command_line_writes_one_and_names_the_gaps(self):
        src = Path(self.tmp.name) / "job.json"
        jobs.save(rich(), src)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["export-job", str(src), "-o", str(self.path)])
        self.assertEqual(code, 0)
        self.assertIn("Kickstart file", err.getvalue())
        self.assertNotIn("/home/me", self.path.read_text())

    def test_the_command_line_prints_to_standard_output(self):
        src = Path(self.tmp.name) / "job.json"
        jobs.save(rich(), src)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            cli.main(["export-job", str(src)])
        self.assertNotIn("/home/me", out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["config"]["target"], "")


class TheJobTemplate(unittest.TestCase):
    def test_it_loads_cleanly_and_is_the_default(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["job-template"]), 0)
        loaded = jobs.from_dict(json.loads(out.getvalue()))
        self.assertEqual(loaded, builder.BuildConfig())

    def test_it_has_a_value_for_every_setting(self):
        import dataclasses
        data = jobshare.template()["config"]
        names = {f.name for f in dataclasses.fields(builder.BuildConfig)}
        self.assertEqual(set(data), names)


if __name__ == "__main__":
    unittest.main()
