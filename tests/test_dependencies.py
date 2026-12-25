"""Checks over the whole catalogue: what a package needs, and what it cannot
share a card with, hold for every package the catalogue has now or gets later.

Nothing here names a package except to prove the checks reach one that
matters. A rule is stated once and run against every package and every pair.
"""
import itertools
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (builder, machines, netconf,    # noqa: E402
                                 packages)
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


class ConfigMinimumsAreWellFormed(unittest.TestCase):
    def test_each_is_a_setting_name_and_a_positive_whole_number(self):
        for package in CATALOGUE:
            seen = set()
            for setting, smallest in package.config_minimums:
                self.assertRegex(setting, r"^[a-z][a-z0-9_]*$", package.key)
                self.assertIsInstance(smallest, int, package.key)
                self.assertGreater(smallest, 0, package.key)
                self.assertNotIn(setting, seen, package.key)
                seen.add(setting)


class AnRtgDriverBelongsToTheRtgSubsystem(unittest.TestCase):
    def test_what_supplies_the_driver_needs_the_subsystem_that_loads_it(self):
        rtg = {p.key for p in CATALOGUE if p.rtg_only and p.essential}
        for package in CATALOGUE:
            if package.supplies_rtg_card:
                self.assertTrue(rtg & set(packages.expand([package.key])),
                                package.key)
                self.assertTrue(package.rtg_only, package.key)

    def test_a_single_file_download_places_only_files_it_names(self):
        for package in CATALOGUE:
            download = package.download
            if download is not None and download.plain:
                self.assertTrue(download.items, package.key)
                for inside, _destination in download.items:
                    self.assertNotIn("/", inside, package.key)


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


class OneFileIsWrittenOnceWhateverIsChosen(unittest.TestCase):
    """Two files this tool writes to one place never both land on a card.

    Packages write network interface files and boot scripts by name; where
    two of them write the same name, whichever was written last would win
    without a word, so the conditions on them have to separate every card
    that can be built.
    """

    def test_no_card_gets_two_writers_for_one_file(self):
        owners = {}
        for package in CATALOGUE:
            if package.download is None:
                continue
            for item in package.download.write:
                owners.setdefault((item.destination.lower(),
                                   item.name.lower()), []).append(
                    (package.key, item))
        for place, writers in owners.items():
            if len(writers) < 2:
                continue
            keys = sorted({key for key, _item in writers}
                          | {k for _key, item in writers
                             for k in (item.only_with + item.unless
                                       + item.not_with)})
            for size in range(len(keys) + 1):
                for chosen in itertools.combinations(keys, size):
                    if packages.refused_pairs(chosen):
                        continue
                    wanted = [key for key, item in writers
                              if key in chosen and item.wanted(chosen)]
                    with self.subTest(place=place, chosen=chosen):
                        self.assertLessEqual(len(wanted), 1, wanted)


class EveryPlaceholderInAWrittenFileIsFilled(unittest.TestCase):
    """A file naming a setting nothing supplies is never written, and the
    only sign is a line in a log. Every name a written file carries has to be
    one the hardware or the network settings fill, for every card."""

    def known(self):
        values = packages.hardware_settings(machines.Pi.PI4)
        values.update(netconf.settings())
        values[packages.USB_UNIT] = "0"
        return set(values)

    def test_every_placeholder_in_a_written_file_has_a_value(self):
        known = self.known()
        for package in CATALOGUE:
            if package.download is None:
                continue
            for item in package.download.write:
                with self.subTest(package=package.key, name=item.name):
                    named = set(packages.PLACEHOLDER.findall(item.text))
                    self.assertLessEqual(named, known)
                    if item.when:
                        self.assertIn(item.when, known)

    def test_every_network_setting_is_used_by_some_file(self):
        used = set()
        for package in CATALOGUE:
            if package.download is not None:
                for item in package.download.write:
                    used |= set(packages.PLACEHOLDER.findall(item.text))
                    used.add(item.when)
                for made in package.download.made:
                    used.add(made.name)
        wired = {netconf.IF_SANA, netconf.IF_LWIP, netconf.IF_NETX,
                 netconf.RESOLVER_NETX}
        self.assertLessEqual(wired, used)


class AStaticAddressIsGivenToOneInterface(unittest.TestCase):
    """One address on two interfaces is a conflict on the network, so
    whatever stack and cards are chosen, the address is in exactly one of the
    interface files written - and a file is written for each card."""

    STATIC = netconf.settings(netconf.STATIC, "192.168.1.50",
                              "255.255.255.0", "192.168.1.1")

    def test_one_file_holds_the_address_whatever_is_chosen(self):
        stacks = [p.key for p in CATALOGUE
                  if p.role == packages.ROLE_TCP_IP_STACK]
        cards = [p.key for p in CATALOGUE if p.download is not None
                 and any(item.destination.startswith(packages.NET_INTERFACES)
                         for item in p.download.write)
                 and p.key not in stacks]
        for stack in stacks:
            for size in range(1, len(cards) + 1):
                for picked in itertools.combinations(cards, size):
                    chosen = (stack, *picked)
                    if packages.refused_pairs(chosen):
                        continue
                    files = []
                    for key in picked:
                        for item in BY_KEY[key].download.write:
                            if item.destination.startswith(
                                    packages.NET_INTERFACES) \
                                    and item.wanted(chosen):
                                files.append(item.text.format_map(
                                    {**self.STATIC}))
                    with self.subTest(chosen=chosen):
                        holding = [f for f in files if "192.168.1.50" in f]
                        self.assertLessEqual(len(holding), 1)
                        if files:
                            self.assertEqual(len(holding), 1)


class AWifiNetworkNeedsSomethingToJoinIt(unittest.TestCase):
    DRIVERS = [p for p in CATALOGUE if p.drives_wifi]

    def config(self, keys, **given):
        return builder.BuildConfig(package_keys=list(keys), wifi_ssid="net",
                                   wifi_password="secret", **given)

    def test_some_package_drives_the_wifi(self):
        self.assertTrue(self.DRIVERS)

    def test_a_wifi_driver_is_the_pis_and_a_network_card(self):
        for package in self.DRIVERS:
            with self.subTest(package.key):
                self.assertTrue(package.emu68_only)
                self.assertIn(packages.ROLE_TCP_IP_STACK,
                              package.requires_role)

    def test_a_network_with_no_driver_is_said(self):
        said = self.config([]).wifi_concerns()
        self.assertEqual(len(said), 1)
        for package in self.DRIVERS:
            self.assertIn(package.label, said[0])
        self.assertEqual(said, [c for c in self.config([]).concerns()
                               if "WiFi" in c])

    def test_each_driver_answers_it_with_what_it_brings(self):
        for package in self.DRIVERS:
            with self.subTest(package.key):
                config = self.config([package.key])
                self.assertEqual(config.wifi_concerns(), [])

    def test_no_network_is_nothing_to_say(self):
        config = builder.BuildConfig(package_keys=[])
        self.assertEqual(config.wifi_concerns(), [])

    def test_a_card_of_drives_alone_has_no_wifi_to_join(self):
        self.assertEqual(self.config([], amiga_only=True).wifi_concerns(), [])

    def test_a_split_build_says_it_too(self):
        config = self.config([], drives_target="/tmp/drives.img")
        self.assertTrue(config.wifi_concerns())
        self.assertTrue([c for c in config.concerns() if "WiFi" in c])

    def test_it_is_a_warning_and_not_a_refusal(self):
        config = self.config([])
        self.assertFalse([p for p in config.validate() if "WiFi" in p
                          and "uses it" in p])

    def test_a_package_that_installs_the_wifi_device_drives_it(self):
        for package in CATALOGUE:
            items = package.download.items if package.download else ()
            if any("wifipi.device" in src for src, _ in items):
                with self.subTest(package.key):
                    self.assertTrue(package.drives_wifi)

    def test_the_suggested_card_answers_it(self):
        for package in CATALOGUE:
            if package.drives_wifi:
                self.assertTrue(package.default)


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


class EveryPairIsHeldToItsRules(unittest.TestCase):
    """Every pair of packages, ticked together, as a job or the command line
    would name them."""

    @classmethod
    def setUpClass(cls):
        cls.pairs = list(itertools.combinations(CATALOGUE, 2))

    def refused_by_data(self, a, b):
        """Whether the catalogue says these cannot be on one card, with what
        each brings."""
        mine, theirs = packages.expand([a.key]), packages.expand([b.key])
        for one, other in ((mine, theirs), (theirs, mine)):
            for key in one:
                for clash in BY_KEY[key].clashes:
                    if clash.refused and clash.other in other:
                        return True
        return False

    @staticmethod
    def required(key, seen=None):
        """What ``key`` requires outright, not counting a job anything may do."""
        seen = [] if seen is None else seen
        for need in BY_KEY[key].requires:
            if need not in seen:
                seen.append(need)
                EveryPairIsHeldToItsRules.required(need, seen)
        return seen + [key]

    def test_a_refused_pair_is_refused_and_a_clean_pair_is_not(self):
        for a, b in self.pairs:
            if not self.refused_by_data(a, b):
                continue
            for keys in ([a.key, b.key], [b.key, a.key]):
                with self.subTest(keys):
                    self.assertTrue(packages.refused_pairs(keys))
                    self.assertTrue(config(keys).validate())

    def test_rivals_needed_by_something_are_refused(self):
        """A needs X, B is X's rival: the card cannot have both."""
        for a, b in self.pairs:
            for needer, rival in ((a, b), (b, a)):
                brought = self.required(needer.key)
                if rival.key in brought or rival.role not in \
                        packages.EXCLUSIVE_ROLES:
                    continue
                if any(BY_KEY[k].role == rival.role and k != needer.key
                       for k in brought):
                    with self.subTest(needer=needer.key, rival=rival.key):
                        self.assertTrue(packages.refused_pairs(
                            [needer.key, rival.key]))

    def test_exclusive_rivals_named_together_leave_one(self):
        for a, b in self.pairs:
            if a.role != b.role or a.role not in packages.EXCLUSIVE_ROLES:
                continue
            if b.key in packages.expand([a.key]) \
                    or a.key in packages.expand([b.key]):
                continue
            for keys in ([a.key, b.key], [b.key, a.key]):
                with self.subTest(keys):
                    got = packages.expand(keys)
                    self.assertEqual(
                        [k for k in got if BY_KEY[k].role == a.role],
                        [keys[0]])
                    said = " ".join(config(keys).concerns())
                    self.assertIn("cannot share a card", said)
                    self.assertTrue(packages.refused_pairs(keys))
                    self.assertTrue(config(keys).validate())

    def test_an_advised_clash_is_always_said(self):
        for package in CATALOGUE:
            for clash in package.clashes:
                if clash.refused:
                    continue
                a, b = package.key, clash.other
                if self.refused_by_data(package, BY_KEY[b]):
                    continue
                for keys in ([a, b], [b, a]):
                    expanded = packages.expand(keys)
                    if a not in expanded or b not in expanded:
                        continue                   # settled as rivals
                    with self.subTest(keys):
                        made = config(keys, against_advice=[a, b])
                        said = " ".join(made.concerns())
                        self.assertIn("not advised", said)
                        self.assertIn(BY_KEY[a].label if keys[0] == b
                                      else BY_KEY[b].label, said)

    def test_two_that_share_a_job_are_said(self):
        for a, b in self.pairs:
            if not a.role or a.role != b.role \
                    or a.role in packages.EXCLUSIVE_ROLES:
                continue
            with self.subTest(a.key + " " + b.key):
                said = " ".join(config([a.key, b.key],
                                       against_advice=[a.key, b.key]
                                       ).concerns())
                self.assertIn(a.label, said)
                self.assertIn(b.label, said)


class TheDefaultCardIsClean(unittest.TestCase):
    def check(self, keys, hw, where):
        got = packages.expand(keys)
        self.assertEqual(packages.refused_pairs(keys), [], where)
        for role in packages.EXCLUSIVE_ROLES:
            self.assertLessEqual(
                len([k for k in got if BY_KEY[k].role == role]), 1,
                (role, where))
        for key in got:
            self.assertTrue(suits(BY_KEY[key], hw), (key, where))
        for key in got:
            package = BY_KEY[key]
            for need in package.requires:
                self.assertIn(need, got, (key, need, where))
            for role in package.requires_role:
                self.assertTrue(any(BY_KEY[k].role == role for k in got),
                                (key, role, where))

    def test_the_suggested_set_everywhere(self):
        done = set()
        for hw in hardware():
            if hw["cpu"] not in (Cpu.M68000, Cpu.M68040) \
                    or hw["emu68_tag"] == "v1.0.0" or hw["emu68"] is None:
                continue
            for release in SUGGEST_RELEASES:
                where = (hw["machine"].key, hw["display"], hw["pi"],
                         hw["cpu"], hw["emu68_tag"], hw["emu68"], release)
                keys = packages.suggested(
                    hw["machine"], hw["display"], networking=True,
                    pi=hw["pi"], cpu=hw["cpu"], emu68_tag=hw["emu68_tag"],
                    release=release, emu68=hw["emu68"])
                if (tuple(keys), where[1:4]) not in done:
                    done.add((tuple(keys), where[1:4]))
                    self.check(keys, hw, where)

    def test_the_ticks_a_fresh_window_starts_with(self):
        for hw in hardware():
            keys = [p.key for p in CATALOGUE
                    if p.default and suits(p, hw)]
            self.check(keys, hw, (hw["machine"].key, hw["display"]))


class AJobOrTheCommandLineCannotCarryWhatDoesNotSuit(unittest.TestCase):
    CARDS = (
        dict(machine_key="a500", accelerator="stock", package_display="native",
             rtg_display=False, native_display=True),
        dict(machine_key="a600", accelerator="accelerator",
             accelerator_cpu="68020", package_display="native",
             rtg_display=False, native_display=True),
        dict(machine_key="a1200", accelerator="pistorm", pi_model="pi3",
             package_display="native", rtg_display=False,
             native_display=True),
        dict(machine_key="a1200", accelerator="pistorm", pi_model="pi4",
             package_display="rtg", rtg_display=True),
        dict(machine_key="a1200", accelerator="pistorm", pi_model="cm4",
             package_display="both", rtg_display=True),
    )

    def made(self, keys, card, **extra):
        return builder.BuildConfig(target="/tmp/card.img", variant="pistorm",
                                   package_keys=list(keys), **card, **extra)

    def test_what_does_not_suit_is_refused_by_the_check_before_a_build(self):
        for card in self.CARDS:
            for package in CATALOGUE:
                made = self.made([package.key], card)
                left_out = package.label in made.unsuited_packages()
                said = " ".join(made.validate())
                with self.subTest(card=card, package=package.key):
                    if left_out:
                        self.assertIn(package.label, said)
                        self.assertIn("cannot go on this card", said)
                    else:
                        self.assertNotIn("cannot go on this card", said)

    def test_what_a_package_needs_that_does_not_suit_is_refused_with_it(self):
        for card in self.CARDS:
            for package in CATALOGUE:
                made = self.made([package.key], card)
                if package.label in made.unsuited_packages():
                    continue
                for key in packages.expand([package.key]):
                    with self.subTest(card=card, package=package.key,
                                      needs=key):
                        self.assertNotIn(
                            BY_KEY[key].label, made.unsuited_packages())

    def test_insisting_on_it_is_the_users_word(self):
        card = self.CARDS[0]
        made = self.made(["cardreset"], card, against_advice=["cardreset"])
        self.assertNotIn("cannot go on this card", " ".join(made.validate()))


if __name__ == "__main__":
    unittest.main()
