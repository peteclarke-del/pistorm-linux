"""The WiFi password is not kept in a saved job or session."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder, jobs   # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
