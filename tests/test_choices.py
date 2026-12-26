"""Package choices: the catalogue data, validation, jobs, the CLI and the plan."""
import contextlib
import dataclasses
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager import cli                          # noqa: E402
from pistorm_imager.core import builder, jobs, packages, plan  # noqa: E402


def config(keys=("zorro",), **given):
    return builder.BuildConfig(
        target="/tmp/card.img", variant="pistorm", rtg_display=True,
        package_display="both", pi_model="pi4", machine_key="a1200",
        package_keys=list(keys), **given)


def asking():
    return [p for p in packages.CATALOGUE if p.choices]


class CatalogueData(unittest.TestCase):
    def test_some_package_asks(self):
        self.assertTrue(asking())

    def test_every_choice_is_well_formed(self):
        for package in asking():
            keys = [c.key for c in package.choices]
            self.assertEqual(len(keys), len(set(keys)), package.key)
            for choice in package.choices:
                with self.subTest(package=package.key, choice=choice.key):
                    self.assertGreaterEqual(len(choice.options), 2)
                    self.assertEqual(len(choice.values),
                                     len(set(choice.values)))
                    self.assertIn(choice.default, choice.values)
                    self.assertTrue(choice.label)

    def test_every_rule_names_a_real_choice_and_value(self):
        for package in packages.CATALOGUE:
            download = package.download
            if download is None:
                continue
            rules = [item.choice for item in download.write]
            rules += [icon.choice for icon in download.icons]
            known = {c.key: c.values for c in package.choices}
            for rule in rules:
                if not rule:
                    continue
                key, *values = rule
                with self.subTest(package=package.key, rule=rule):
                    self.assertIn(key, known)
                    self.assertTrue(values)
                    for value in values:
                        self.assertIn(value, known[key])

    def test_every_answer_changes_something(self):
        for package in asking():
            download = package.download
            used = {rule[0] for rule in
                    [i.choice for i in download.write]
                    + [i.choice for i in download.icons] if rule}
            for choice in package.choices:
                with self.subTest(package=package.key, choice=choice.key):
                    self.assertIn(choice.key, used)


class Answers(unittest.TestCase):
    def setUp(self):
        self.zorro = packages.CATALOGUE_BY_KEY["zorro"]

    def test_missing_answers_take_the_default(self):
        self.assertEqual(packages.picks_for(self.zorro),
                         {"start": "desktop", "meter": "no"})

    def test_a_given_answer_wins(self):
        self.assertEqual(
            packages.picks_for(self.zorro, {"start": "window"})["start"],
            "window")

    def test_a_package_that_asks_nothing_has_no_answers(self):
        plain = next(p for p in packages.CATALOGUE if not p.choices)
        self.assertEqual(packages.picks_for(plain, {"x": "y"}), {})

    def test_rules(self):
        self.assertTrue(packages.rule_holds((), None))
        self.assertTrue(packages.rule_holds(("a", "x", "y"), {"a": "y"}))
        self.assertFalse(packages.rule_holds(("a", "x"), {"a": "z"}))
        self.assertFalse(packages.rule_holds(("a", "x"), None))


class Validation(unittest.TestCase):
    def problems(self, **choices):
        return config(package_choices=choices).validate()

    def test_a_good_answer_is_accepted(self):
        self.assertFalse([p for p in self.problems(zorro={"start": "window"})
                          if "zorro" in p.lower()])

    def test_an_unknown_package_is_refused(self):
        self.assertTrue(any("nothing" in p and "not a package" in p
                            for p in self.problems(nothing={"a": "b"})))

    def test_an_unknown_choice_is_refused(self):
        said = [p for p in self.problems(zorro={"colour": "red"})
                if "colour" in p]
        self.assertEqual(len(said), 1)
        self.assertIn("start", said[0])

    def test_an_unknown_value_is_refused(self):
        said = [p for p in self.problems(zorro={"start": "sideways"})
                if "sideways" in p]
        self.assertEqual(len(said), 1)
        self.assertIn("desktop, window, none", said[0])

    def test_a_package_that_is_not_chosen_is_a_concern_not_a_problem(self):
        card = config(keys=(), package_choices={"zorro": {"start": "none"}})
        self.assertFalse([p for p in card.validate() if "zorro" in p.lower()])
        self.assertTrue(any("not chosen" in c for c in card.concerns()))

    def test_a_chosen_package_raises_no_concern(self):
        card = config(package_choices={"zorro": {"start": "none"}})
        self.assertFalse([c for c in card.concerns() if "choices" in c])


class JobsKeepThem(unittest.TestCase):
    def test_round_trip(self):
        card = config(package_choices={"zorro": {"start": "window",
                                                 "meter": "yes"}})
        with tempfile.TemporaryDirectory() as tmp:
            path = jobs.save(card, Path(tmp) / "job.json")
            self.assertEqual(jobs.load(path).package_choices,
                             card.package_choices)

    def test_an_old_job_has_none_and_builds_the_defaults(self):
        payload = jobs.to_dict(config())
        del payload["config"]["package_choices"]
        loaded = jobs.from_dict(payload)
        self.assertEqual(loaded.package_choices, {})
        self.assertEqual(loaded.validate(), config().validate())

    def test_the_template_and_export_carry_them(self):
        self.assertEqual(
            jobs.to_dict(builder.BuildConfig(), secrets=True)
            ["config"]["package_choices"], {})
        from pistorm_imager.core import jobshare              # noqa: PLC0415
        card = config(package_choices={"zorro": {"start": "none"}})
        self.assertEqual(
            jobshare.export_dict(card)["config"]["package_choices"],
            {"zorro": {"start": "none"}})


class CommandLine(unittest.TestCase):
    def test_parsing(self):
        self.assertEqual(
            cli.parse_choices(["zorro.start=window", "zorro.meter=yes",
                               "other.x=1"]),
            {"zorro": {"start": "window", "meter": "yes"},
             "other": {"x": "1"}})

    def test_a_malformed_entry_is_refused(self):
        for entry in ("zorro", "zorro.start", "start=window", "zorro.=x",
                      "zorro.start="):
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    cli.parse_choices([entry])

    def _dry_run(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            path = jobs.save(config(), Path(tmp) / "job.json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["build", "--job", str(path), "--dry-run",
                                 *extra])
            return code, out.getvalue()

    def test_the_dry_run_names_the_answers(self):
        _code, text = self._dry_run("--choice", "zorro.start=window")
        self.assertIn("How Zorro starts: File manager window", text)
        self.assertIn("Start ZorroMeter with Workbench: No", text)

    def test_the_dry_run_lists_the_files_each_answer_writes(self):
        _c, desktop = self._dry_run()
        _c, none = self._dry_run("--choice", "zorro.start=none",
                                 "--choice", "zorro.meter=yes")
        self.assertIn("WBStartup/Zorro ", desktop)
        self.assertNotIn("WBStartup/Zorro ", none)
        self.assertIn("WBStartup/ZorroMeter ", none)
        self.assertNotIn("WBStartup/ZorroMeter ", desktop)

    def test_a_bad_value_stops_the_dry_run(self):
        code, text = self._dry_run("--choice", "zorro.start=sideways")
        self.assertEqual(code, 1)
        self.assertIn("sideways", text)

    def test_the_list_names_options_and_defaults(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["choices", "zorro"]), 0)
        text = out.getvalue()
        self.assertIn("zorro.start", text)
        self.assertIn("window  File manager window", text)
        self.assertIn("Desktop (default)", text)


if __name__ == "__main__":
    unittest.main()
