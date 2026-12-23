"""Checks over the whole catalogue: what a package needs, and what it cannot
share a card with, hold for every package the catalogue has now or gets later.

Nothing here names a package except to prove the checks reach one that
matters. A rule is stated once and run against every package and every pair.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import builder, machines, packages      # noqa: E402
from pistorm_imager.core.machines import Accelerator, Cpu, Display, Pi  # noqa: E402

CATALOGUE = packages.CATALOGUE
BY_KEY = packages.CATALOGUE_BY_KEY
ROLES = {p.role for p in CATALOGUE if p.role}
RELEASES = (None, (1, 3), (2, 4), (3, 0), (3, 1), (3, 2), (3, 5), (3, 9))
SUGGEST_RELEASES = (None, (3, 2))
EMU68_TAGS = ("", "v1.0.0", "v1.1.0")


def _grid():
    """Every combination of the choices that decide what suits a card.

    Machines that differ only in name, and processors that differ only in
    a generation nothing is stated for, are not told apart.
    """
    seen = set()
    chosen = []
    for machine in machines.MACHINES:
        shape = (machine.chipset, machine.pcmcia_slot)
        if shape not in seen:
            seen.add(shape)
            chosen.append(machine)
    out = []
    for machine in chosen:
        for display in Display:
            for pi in (None, *Pi):
                for cpu in (Cpu.M68000, Cpu.M68020, Cpu.M68040, Cpu.M68060):
                    for tag in EMU68_TAGS:
                        for emu68 in (None, False, True):
                            out.append(dict(machine=machine, display=display,
                                            pi=pi, cpu=cpu, emu68_tag=tag,
                                            emu68=emu68))
    return out


GRID = _grid()


def hardware():
    return GRID


def suits(package, hw):
    return package.suits(hw["machine"].chipset, hw["display"], pi=hw["pi"],
                         cpu=hw["cpu"], emu68_tag=hw["emu68_tag"],
                         machine=hw["machine"], emu68=hw["emu68"])


def on_its_own(package):
    """The package with its requirements taken away: what it asks of the
    machine for itself."""
    import dataclasses                                       # noqa: PLC0415
    return dataclasses.replace(package, requires=(), requires_role=())


def config(keys, **given):
    given.setdefault("machine_key", "a1200")
    return builder.BuildConfig(target="/tmp/card.img", variant="pistorm",
                               rtg_display=True, package_display="both",
                               pi_model="pi4", package_keys=list(keys),
                               **given)


class EveryNameIsInTheCatalogue(unittest.TestCase):
    def test_requires_after_and_clashes_name_real_packages(self):
        for package in CATALOGUE:
            for field in ("requires", "after"):
                for key in getattr(package, field):
                    with self.subTest(package=package.key, field=field):
                        self.assertIn(key, BY_KEY)
                        self.assertNotEqual(key, package.key)
            for clash in package.clashes:
                with self.subTest(package=package.key, clash=clash.other):
                    self.assertIn(clash.other, BY_KEY)
                    self.assertNotEqual(clash.other, package.key)

    def test_a_required_job_is_done_by_some_package(self):
        for package in CATALOGUE:
            for role in package.requires_role:
                with self.subTest(package=package.key, role=role):
                    self.assertIn(role, ROLES)
                    self.assertNotEqual(role, package.role)

    def test_exclusive_roles_are_roles_some_package_has(self):
        for role in packages.EXCLUSIVE_ROLES:
            self.assertGreaterEqual(
                len([p for p in CATALOGUE if p.role == role]), 2, role)

    def test_keys_are_unique(self):
        keys = [p.key for p in CATALOGUE]
        self.assertEqual(len(keys), len(set(keys)))


class NothingNeedsItself(unittest.TestCase):
    def test_requires_has_no_cycles(self):
        def walk(key, trail):
            self.assertNotIn(key, trail, " -> ".join(trail + (key,)))
            for need in BY_KEY[key].requires:
                walk(need, trail + (key,))
        for package in CATALOGUE:
            walk(package.key, ())

    def test_the_job_a_package_needs_is_not_one_it_does(self):
        """A stack that needed a stack would be met by itself, or by nothing."""
        for package in CATALOGUE:
            closure = packages.expand([package.key])
            roles = packages.roles_needed([package.key])
            if package.role:
                with self.subTest(package.key):
                    self.assertNotIn(package.role, roles)
            self.assertEqual(len(closure), len(set(closure)))


class WhatIsRequiredIsAvailableWhereThePackageIs(unittest.TestCase):
    """A requirement narrower than the package is a hole: the package is
    offered, and cannot be had."""

    def test_every_requirement_suits_wherever_the_package_does(self):
        for package in CATALOGUE:
            if not package.requires:
                continue
            alone = on_its_own(package)
            needs = [BY_KEY[k] for k in packages.expand([package.key])
                     if k != package.key]
            hits = {need.key for hw in hardware() if suits(alone, hw)
                    for need in needs if not suits(need, hw)}
            with self.subTest(package.key):
                self.assertEqual(hits, set(),
                                 f"{package.key} is offered where "
                                 f"{sorted(hits)} is not")

    def test_a_required_job_has_a_package_wherever_the_package_is(self):
        for package in CATALOGUE:
            for role in package.requires_role:
                members = [p for p in CATALOGUE if p.role == role]
                for hw in hardware():
                    if suits(on_its_own(package), hw):
                        with self.subTest(package.key):
                            self.assertTrue(any(suits(m, hw)
                                                for m in members), role)
                            break

    def test_the_recommended_package_for_a_job_suits_wherever_it_is_needed(self):
        for package in CATALOGUE:
            for role in package.requires_role:
                pick = BY_KEY[packages.recommended_for(role)]
                for hw in hardware():
                    if suits(on_its_own(package), hw) and not suits(pick, hw):
                        self.fail(f"{package.key} needs {role}; {pick.key} "
                                  f"is brought and does not suit")

    def test_a_requirement_is_not_advised_against_where_the_package_is_not(self):
        """The release being installed: what a requirement needs newer than
        the package says it needs is a gap in the package's own advice."""
        for package in CATALOGUE:
            for key in packages.expand([package.key]):
                need = BY_KEY[key]
                if key == package.key:
                    continue
                for advice in need.os_advice:
                    if not advice.below or advice.provided:
                        continue
                    for release in RELEASES:
                        if not advice.applies(release):
                            continue
                        said = package.os_reasons(release)
                        with self.subTest(package=package.key, need=key,
                                          release=release):
                            self.assertTrue(
                                any(need.label in line for line in said),
                                f"{package.key} on {release} is not warned "
                                f"about {key}")


class WhatAPackageCannotWorkWithoutIsRequired(unittest.TestCase):
    """The needs the catalogue can recognise from what a package does."""

    def test_a_network_interface_needs_a_stack(self):
        """What describes an interface to a stack is useless without one."""
        for package in CATALOGUE:
            if package.download is None or package.role:
                continue
            writes = [w for w in package.download.write
                      if w.destination.startswith(packages.NET_INTERFACES)]
            if writes:
                with self.subTest(package.key):
                    self.assertIn(packages.ROLE_TCP_IP_STACK,
                                  packages.roles_needed([package.key]))

    def test_what_is_only_for_an_rtg_screen_brings_what_the_screen_holds_on(self):
        held = [p.key for p in CATALOGUE if p.rtg_only and p.essential]
        self.assertTrue(held)
        for package in CATALOGUE:
            if package.rtg_only and not package.essential:
                with self.subTest(package.key):
                    self.assertTrue(set(held) & set(
                        packages.expand([package.key])))

    def test_what_needs_an_unsuitable_package_is_unsuitable(self):
        for package in CATALOGUE:
            needs = [BY_KEY[k] for k in packages.expand([package.key])
                     if k != package.key]
            for hw in hardware():
                if not suits(package, hw):
                    continue
                for need in needs:
                    if not suits(need, hw):
                        self.fail(f"{package.key} suits where its "
                                  f"requirement {need.key} does not")


class RivalsAreNeverRequiredTogether(unittest.TestCase):
    def rivals(self, keys):
        seen: dict[str, str] = {}
        out = []
        for key in keys:
            role = BY_KEY[key].role
            if role in packages.EXCLUSIVE_ROLES:
                if role in seen:
                    out.append((seen[role], key))
                seen[role] = key
        return out

    def test_what_one_package_brings_holds_no_two_rivals(self):
        for package in CATALOGUE:
            with self.subTest(package.key):
                self.assertEqual(
                    self.rivals(packages.expand([package.key])), [])

    def test_what_one_package_brings_holds_no_refused_pair(self):
        for package in CATALOGUE:
            with self.subTest(package.key):
                self.assertEqual(packages.refused_pairs([package.key]), [])

    def test_a_package_never_requires_what_it_is_refused_with(self):
        for package in CATALOGUE:
            brought = packages.expand([package.key])
            for clash in package.clashes:
                if clash.refused:
                    with self.subTest(package=package.key, clash=clash.other):
                        self.assertNotIn(clash.other, brought)
            for key in brought:
                for clash in BY_KEY[key].clashes:
                    if clash.refused:
                        with self.subTest(package=package.key, brought=key):
                            self.assertNotIn(clash.other, brought)


if __name__ == "__main__":
    unittest.main()
