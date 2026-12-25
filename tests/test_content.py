"""What a collection is divided into, and what a given Amiga can run."""
import dataclasses
import os
import re
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (amigainfo, amigaos, compat, content, netconf,  # noqa: E402
                                 machines, packages, rdb)
from pistorm_imager.core.util import Progress  # noqa: E402



def _resident(version: int, revision: int, name: bytes) -> bytes:
    """A minimal hunk file whose code holds a Resident structure."""
    import struct                                           # noqa: PLC0415
    ident = name + b" %d.%d (1.1.99)\0" % (version, revision)
    code = bytearray(b"\x70\xff\x4e\x75")               # moveq #-1,d0; rts
    at = len(code)
    code += b"\x4a\xfc" + struct.pack(">I", at) + struct.pack(">I", 0)
    code += bytes([0x80, version, 9, 0]) + struct.pack(">II", 0, 0)
    code += struct.pack(">I", 0)
    pointer = len(code)
    code += ident
    while len(code) % 4:
        code += b"\0"
    struct.pack_into(">I", code, at + 18, pointer)
    longs = len(code) // 4
    return (struct.pack(">IIIIII", 0x3F3, 0, 1, 0, 0, longs)
            + struct.pack(">II", 0x3E9, longs) + bytes(code)
            + struct.pack(">I", 0x3F2))

class TestDiscover(unittest.TestCase):
    def tree(self, container: str, *names: str) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="pistorm-content-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for name in names:
            (folder / container / name / "Title").mkdir(parents=True)
        return folder

    def test_categories_come_from_the_tree_not_a_fixed_list(self):
        found = content.discover(self.tree("WHDLOAD", "AGA", "Cracktros",
                                           "SomethingNew"))
        self.assertEqual([c.label for c in found],
                         ["AGA", "Cracktros", "SomethingNew"])

    def test_an_unknown_category_is_offered_with_nothing_assumed(self):
        found = content.discover(self.tree("WHDLOAD", "SomethingNew"))
        self.assertIsNone(found[0].needs)
        a500 = machines.MACHINES_BY_KEY["a500"]
        self.assertTrue(found[0].suits(a500))

    def test_aga_and_cd32_do_not_suit_a_machine_without_aga(self):
        found = content.discover(self.tree("WHDLOAD", "AGA", "CD32", "OCS"))
        a500 = machines.MACHINES_BY_KEY["a500"]
        self.assertEqual(sorted(content.unsuitable(found, a500)),
                         ["WHDLOAD/AGA", "WHDLOAD/CD32"])

    def test_an_aga_machine_can_run_all_of_them(self):
        found = content.discover(self.tree("WHDLOAD", "AGA", "CD32", "OCS"))
        aga = next(m for m in machines.MACHINES if m.aga)
        self.assertEqual(content.unsuitable(found, aga), [])

    def test_cdtv_is_an_ocs_machine_so_it_suits_an_a500(self):
        """Easy to assume a CD category means AGA; CDTV is an A500 with a CD."""
        found = content.discover(self.tree("WHDLOAD", "CDTV"))
        self.assertTrue(found[0].suits(machines.MACHINES_BY_KEY["a500"]))

    def test_the_name_on_disk_is_kept_whatever_its_case(self):
        """The copy matches the real path, so the case has to survive."""
        found = content.discover(self.tree("WHDLOAD", "Cinemaware"))
        self.assertEqual(found[0].path, "WHDLOAD/Cinemaware")

    def test_entries_are_counted_so_the_size_of_a_choice_is_visible(self):
        folder = self.tree("WHDLOAD", "OCS")
        for extra in ("A", "B", "C"):
            (folder / "WHDLOAD" / "OCS" / extra).mkdir()
        self.assertEqual(content.discover(folder)[0].entries, 4)

    def test_a_program_beside_the_collection_can_be_left_out(self):
        """These were offered nowhere, so a drive could only be taken whole.

        A Games drive keeps its WHDLoad collection in one drawer and forty
        native titles beside it. Only the collection was divided into things
        that could be excluded, so the rest went onto an ECS machine whatever
        they needed.
        """
        folder = Path(tempfile.mkdtemp(prefix="pistorm-content-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "SomeGame").mkdir()
        found = content.discover(folder)
        self.assertEqual([c.path for c in found], ["SomeGame"])

    def test_a_title_that_names_its_own_chipset_is_judged_by_it(self):
        folder = Path(tempfile.mkdtemp(prefix="pistorm-content-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for name in ("Turrican2AGA", "DeepCoreCD32", "Saga", "Doom"):
            (folder / name).mkdir()
        needs = {c.label: c.needs for c in content.discover(folder)}
        self.assertEqual(needs["Turrican2AGA"], machines.Chipset.AGA)
        self.assertEqual(needs["DeepCoreCD32"], machines.Chipset.AGA)
        #  "Saga" ends in the same three letters and means nothing by them.
        self.assertIsNone(needs["Saga"])
        self.assertIsNone(needs["Doom"])

    def test_the_ones_this_machine_cannot_run_start_switched_off(self):
        folder = Path(tempfile.mkdtemp(prefix="pistorm-content-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for name in ("Turrican2AGA", "Doom"):
            (folder / name).mkdir()
        found = content.discover(folder)
        a500 = machines.MACHINES_BY_KEY["a500ecs"]
        self.assertEqual(content.unsuitable(found, a500), ["Turrican2AGA"])
        a1200 = next(m for m in machines.MACHINES if m.aga)
        self.assertEqual(content.unsuitable(found, a1200), [])

    def test_hidden_drawers_are_not_offered(self):
        folder = Path(tempfile.mkdtemp(prefix="pistorm-content-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / ".backdrop").mkdir()
        (folder / "Real").mkdir()
        self.assertEqual([c.path for c in content.discover(folder)], ["Real"])

    def test_a_loose_file_is_offered_when_its_name_says_what_it_needs(self):
        """Turrican2AGA on a real drive is a launcher, not a drawer.

        A rule about drawers alone missed the one title on the whole drive
        that could be identified, while listing every file would have buried
        it in save files and icons.
        """
        folder = Path(tempfile.mkdtemp(prefix="pistorm-content-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "Turrican2AGA").write_bytes(b"launcher")
        (folder / "Turrican2AGA.info").write_bytes(b"icon")
        (folder / "T2SavedData.dat").write_bytes(b"save")
        found = {c.path for c in content.discover(folder)}
        self.assertEqual(found, {"Turrican2AGA"})

    def test_an_image_offers_the_same_choices_as_a_folder(self):
        """A drive imported from an .hdf was offered nothing at all."""
        class FakeEntry:
            def __init__(self, name, is_dir, anode=0):
                self.name, self.is_dir, self.anode, self.size = (
                    name, is_dir, anode, 0)

        class FakeVolume:
            def listdir(self, where=0):
                if where == 0:
                    return [FakeEntry("WHDLOAD", True, 1),
                            FakeEntry("Doom", True, 2),
                            FakeEntry("Turrican2AGA", False),
                            FakeEntry("Turrican2AGA.info", False),
                            FakeEntry(".backdrop", True, 3)]
                if where == 1:
                    return [FakeEntry("AGA", True, 4),
                            FakeEntry("OCS", True, 5)]
                return []

        found = content.discover_volume(FakeVolume())
        self.assertEqual([c.path for c in found],
                         ["WHDLOAD/AGA", "WHDLOAD/OCS", "Doom",
                          "Turrican2AGA"])
        a500 = machines.MACHINES_BY_KEY["a500ecs"]
        self.assertEqual(sorted(content.unsuitable(found, a500)),
                         ["Turrican2AGA", "WHDLOAD/AGA"])

    def test_an_unreadable_image_offers_nothing_rather_than_failing(self):
        class Broken:
            def listdir(self, where=0):
                raise OSError("no")
        self.assertEqual(content.discover_volume(Broken()), [])

    def test_a_launcher_takes_what_it_runs_with_it(self):
        """Turrican2AGA is fourteen bytes reading "AmigaGame.exe".

        Leaving the launcher out and keeping the program it names wastes the
        space the exclusion was for, on something nothing can now reach.
        """
        files = {"Turrican2AGA": b"AmigaGame.exe\n",
                 "AmigaGame.exe": b"\x00\x00\x03\xf3" + b"x" * 900,
                 "Doom": None}
        self.assertEqual(
            content.followed(["Turrican2AGA"], files.get, list(files)),
            ["AmigaGame.exe"])

    def test_a_launcher_that_stays_pins_what_it_runs(self):
        #  A shared engine survives as long as anything still runs it.
        files = {"Turrican2AGA": b"AmigaGame.exe\n",
                 "SomethingElse": b"AmigaGame.exe\n",
                 "AmigaGame.exe": b"\x00\x00\x03\xf3" + b"x" * 900}
        self.assertEqual(
            content.followed(["Turrican2AGA"], files.get, list(files)), [])

    def test_a_choice_of_its_own_is_never_taken_away_behind_your_back(self):
        files = {"Turrican2AGA": b"AmigaGame.exe\n", "AmigaGame.exe": b"prog"}
        self.assertEqual(
            content.followed(["Turrican2AGA"], files.get, list(files),
                             offered=["AmigaGame.exe"]), [])

    def test_a_program_is_not_mistaken_for_a_launcher(self):
        #  Amiga executables start with a hunk header, and are not text.
        files = {"Game": b"\x00\x00\x03\xf3\x00\x01", "Data": b"x"}
        self.assertEqual(content.followed(["Game"], files.get, list(files)), [])

    def test_something_too_big_to_be_a_launcher_is_not_followed(self):
        files = {"Readme": b"Data\n" * 400, "Data": b"x"}
        self.assertTrue(len(files["Readme"]) > content.LAUNCHER_LIMIT)
        self.assertEqual(content.followed(["Readme"], files.get, list(files)),
                         [])

    def test_a_name_it_mentions_that_is_not_there_is_ignored(self):
        files = {"Launcher": b"NotOnThisDrive\n"}
        self.assertEqual(content.followed(["Launcher"], files.get,
                                          list(files)), [])

    def test_the_build_really_calls_it_for_a_folder(self):
        """Exercises the builder's own wrapper, not just the rule.

        The rule was tested and passed while the builder used `content`
        without importing it - a NameError that would only have appeared an
        hour into a real build.
        """
        from pistorm_imager.core import builder                # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-follow-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "Turrican2AGA").write_bytes(b"AmigaGame.exe\n")
        (folder / "AmigaGame.exe").write_bytes(b"\x00\x00\x03\xf3" + b"x" * 900)
        (folder / "Doom").mkdir()
        spec = builder.AmigaPartitionSpec("DH1", None, "PFS3", False, 0,
                                          content_folder=str(folder),
                                          exclude=["Turrican2AGA"])
        out = builder._follow_launchers(spec, None, folder, Progress())
        self.assertEqual(sorted(out), ["AmigaGame.exe", "Turrican2AGA"])

    def test_the_build_really_calls_it_for_an_image(self):
        from pistorm_imager.core import builder                # noqa: PLC0415

        class FakeEntry:
            def __init__(self, name, is_dir, data=b""):
                self.name, self.is_dir, self.anode = name, is_dir, 0
                self.size, self.data = len(data), data

        class FakeVolume:
            entries = [FakeEntry("Turrican2AGA", False, b"AmigaGame.exe\n"),
                       FakeEntry("AmigaGame.exe", False, b"\x00\x00\x03\xf3"),
                       FakeEntry("Doom", True)]

            def listdir(self, where=0):
                return self.entries if where == 0 else []

            def read_file(self, entry):
                return entry.data

        spec = builder.AmigaPartitionSpec("DH1", None, "PFS3", False, 0,
                                          content_hdf="/some.hdf",
                                          exclude=["Turrican2AGA"])
        out = builder._follow_launchers(spec, FakeVolume(), None, Progress())
        self.assertEqual(sorted(out), ["AmigaGame.exe", "Turrican2AGA"])

    def test_nothing_excluded_means_nothing_to_follow(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        spec = builder.AmigaPartitionSpec("DH1", None, "PFS3", False, 0)
        self.assertEqual(builder._follow_launchers(spec, None, None,
                                                   Progress()), [])

    def test_a_folder_that_is_not_there(self):
        self.assertEqual(content.discover("/no/such/place"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class Dependencies(unittest.TestCase):
    """A package that cannot run alone must bring what it needs."""

    def test_mui_applications_pull_mui_in(self):
        for key in ("igame", "netsurf", "amftp", "wookiechat"):
            with self.subTest(key):
                self.assertIn("mui", packages.expand([key]),
                              f"{key} is a MUI application and would open "
                              f"nothing without muimaster.library")

    def test_a_dependency_comes_before_what_needs_it(self):
        order = packages.expand(["igame"])
        self.assertLess(order.index("mui"), order.index("igame"))

    def test_expand_keeps_what_was_asked_for_and_adds_no_duplicates(self):
        keys = ["igame", "amftp", "netsurf"]
        out = packages.expand(keys)
        self.assertEqual(len(out), len(set(out)))
        for key in keys:
            self.assertIn(key, out)

    def test_mui_assigns_itself_in_user_startup(self):
        #  Copying MUI's files is not enough: it is found through MUI:, and
        #  its libraries only through LIBS: having MUI:Libs added to it.
        lines = "\n".join(packages.CATALOGUE_BY_KEY["mui"].startup)
        self.assertIn("Assign >NIL: MUI: SYS:System/MUI", lines)
        self.assertIn("ADD LIBS: MUI:Libs", lines)

    def test_a_shared_library_is_only_copied_once(self):
        #  Several packages want codesets.library, and the writer refuses to
        #  overwrite a file that is already there, so a second copy would end
        #  the build rather than merely waste time.
        real = packages.fetch
        packages.fetch = lambda package, *_a, **_k: [
            ("/nowhere/codesets.library", "Libs"),
            (f"/nowhere/{package.key}", f"Internet/{package.key}")]
        try:
            pairs = packages.overlays_for(["wookiechat", "amftp"],
                                          allow_download=True)
        finally:
            packages.fetch = real
        self.assertEqual(len(pairs), len(set(pairs)))
        codesets = [d for s, d in pairs if s.endswith("codesets.library")]
        self.assertEqual(len(codesets), 1, "copied more than once")


class ExcludedDrawerIcons(unittest.TestCase):
    """Leaving a category out must take its icon with it."""

    def test_the_drawers_icon_goes_too(self):
        skip = ["whdload/aga"]
        self.assertTrue(amigaos._excluded("whdload/aga", skip))
        self.assertTrue(amigaos._excluded("whdload/aga/game", skip))
        self.assertTrue(amigaos._excluded("whdload/aga.info", skip),
                        "the icon was left behind, so Workbench shows a "
                        "drawer that is not on the card")

    def test_a_similarly_named_drawer_is_kept(self):
        skip = ["whdload/aga"]
        self.assertFalse(amigaos._excluded("whdload/agatha", skip))
        self.assertFalse(amigaos._excluded("whdload/agatha.info", skip))
        self.assertFalse(amigaos._excluded("whdload/ocs", skip))


class IconPositions(unittest.TestCase):
    """Copied icons must not all claim the same square of the window."""

    def _icon(self, x, y):
        import struct
        raw = bytearray(amigainfo.DISKOBJECT_SIZE)
        struct.pack_into(">II", raw, amigainfo.CURRENT_X, x, y)
        return bytes(raw)

    def test_a_snapshotted_position_is_forgotten(self):
        import struct
        out = amigainfo.clear_position(self._icon(120, 48))
        x, y = struct.unpack_from(">II", out, amigainfo.CURRENT_X)
        self.assertEqual(x, amigainfo.NO_ICON_POSITION)
        self.assertEqual(y, amigainfo.NO_ICON_POSITION)

    def test_nothing_else_in_the_icon_changes(self):
        before = self._icon(10, 20)
        after = amigainfo.clear_position(before)
        self.assertEqual(len(after), len(before))
        self.assertEqual(after[:amigainfo.CURRENT_X],
                         before[:amigainfo.CURRENT_X])
        self.assertEqual(after[amigainfo.CURRENT_Y + 4:],
                         before[amigainfo.CURRENT_Y + 4:])

    def test_something_too_short_to_be_an_icon_is_left_alone(self):
        self.assertEqual(amigainfo.clear_position(b"nope"), b"nope")


class DrawerIconTypes(unittest.TestCase):
    """Only a drawer icon may be given to a drawer."""

    def _icon(self, kind, drawerdata):
        import struct
        raw = bytearray(amigainfo.DISKOBJECT_SIZE)
        struct.pack_into(">H", raw, 0, amigainfo.MAGIC)
        raw[amigainfo.TYPE_OFFSET] = kind
        struct.pack_into(">I", raw, amigainfo.DRAWER_DATA, drawerdata)
        return bytes(raw)

    def test_a_drawer_icon_is_accepted(self):
        self.assertTrue(amigainfo.is_drawer_icon(self._icon(2, 0x1234)))

    def test_a_project_icon_is_refused(self):
        #  This is the one that produced "unable to open script": a drawer
        #  wearing the project icon of somebody's installer.
        self.assertFalse(amigainfo.is_drawer_icon(self._icon(4, 0)))

    def test_a_tool_icon_is_refused(self):
        self.assertFalse(amigainfo.is_drawer_icon(self._icon(3, 0)))

    def test_a_drawer_icon_with_no_drawer_data_is_refused(self):
        self.assertFalse(amigainfo.is_drawer_icon(self._icon(2, 0)))

    def test_something_that_is_not_an_icon_is_refused(self):
        self.assertFalse(amigainfo.is_drawer_icon(b"not an icon at all"))
        self.assertFalse(amigainfo.is_drawer_icon(
            bytes(amigainfo.DISKOBJECT_SIZE)))


class SoftKickBeforeIPrefs(unittest.TestCase):
    """The disk icon.library must replace the ROM one, or icons stay blank.

    A modern Amiga icon keeps its picture in an appended OS3.5 colour chunk
    and leaves the classic image 0x0.  Kickstart 3.1's icon.library 40.1
    cannot read that and draws nothing, so a card full of good icons comes up
    with half of them blank.  Soft-kicking the replacement from
    S:User-Startup does not work: IPrefs has already opened the ROM one, and
    a library in use cannot be flushed.  Booted and asked, the Amiga answered
    "icon.library 40.1" while 51.4 sat unused in LIBS:.
    """

    LINES = ["IF EXISTS LIBS:icon.library",
             "   C:LoadResident LIBS:icon.library",
             "EndIF"]

    def _edit(self, body):
        from pistorm_imager.core.util import Progress          # noqa: PLC0415
        editor = amigaos.StartupSequenceEditor(self.LINES, Progress())
        out = editor.offer("S/Startup-Sequence", body.encode("latin-1"))
        return editor, out.decode("latin-1")

    def test_the_soft_kick_goes_in_before_iprefs(self):
        editor, out = self._edit(
            "C:SetPatch QUIET\nBindDrivers\nC:IPrefs\nC:LoadWB\n")
        self.assertTrue(editor.inserted)
        lines = [line.strip() for line in out.splitlines()]
        self.assertLess(lines.index("C:LoadResident LIBS:icon.library"),
                        lines.index("C:IPrefs"))

    def test_everything_that_was_there_is_still_there(self):
        body = "C:SetPatch QUIET\nBindDrivers\nC:IPrefs\nC:LoadWB\n"
        _editor, out = self._edit(body)
        for line in body.splitlines():
            self.assertIn(line, out)

    def test_another_file_is_left_completely_alone(self):
        from pistorm_imager.core.util import Progress          # noqa: PLC0415
        editor = amigaos.StartupSequenceEditor(self.LINES, Progress())
        self.assertEqual(editor.offer("S/User-Startup", b"anything"),
                         b"anything")
        self.assertEqual(editor.offer("C/Copy", b"binary"), b"binary")
        self.assertFalse(editor.inserted)

    def test_a_startup_with_no_iprefs_is_not_mangled(self):
        #  Better to leave it alone and say so than to guess at a place.
        editor, out = self._edit("Echo \"a strange startup\"\n")
        self.assertFalse(editor.inserted)
        self.assertEqual(out, "Echo \"a strange startup\"\n")

    def test_it_is_only_inserted_once(self):
        editor, out = self._edit(
            "C:SetPatch\nC:IPrefs\nC:ConClip\nC:IPrefs\n")
        self.assertEqual(out.count("C:LoadResident LIBS:icon.library"), 1)

class WhdloadNeedsKickstarts(unittest.TestCase):
    """A slave asks WHDLoad for the Kickstart the game expects."""

    def test_the_card_says_the_images_have_to_be_supplied(self):
        #  These are Commodore ROM images. They used to be copied out of a
        #  donor system; nothing publishes them, so with the donor gone the
        #  only honest thing is to say so where the package is chosen.
        note = packages.CATALOGUE_BY_KEY["whdload"].note.lower()
        self.assertIn("kickstart", note)
        self.assertIn("devs/kickstarts", note)


class UpdatesForAnAcceleratedMachine(unittest.TestCase):
    """Workbench 3.1 is not set up for the CPU a PiStorm provides.

    Its SetPatch is 40.16 from 1994, which predates the 68040 and does not
    set one up, and its 68040.library is 37.30.  On a card built from the
    floppies that leaves WHDLoad taking a privilege violation the moment it
    tries to start a game.
    """

    def test_the_cpu_libraries_are_offered_as_an_update(self):
        keys = {p.key for p in
                packages.in_category(packages.Category.SPEED)}
        self.assertIn("mmulib", keys)

    def test_whdload_does_not_drag_in_what_stops_it_working(self):
        """These were once required by WHDLoad.  It was exactly backwards.

        Built one variable at a time against a card proven to run a game:
        SetPatch 44.38 alone leaves WHDLoad hanging on a black screen, and
        MMULib alone gives a yellow screen - a CPU exception with no OS left
        to draw a Guru.  Either of them stops every game.
        """
        self.assertNotIn("mmulib", packages.expand(["whdload"]))

    def test_the_cpu_patches_are_off_by_default(self):
        package = packages.CATALOGUE_BY_KEY["mmulib"]
        self.assertFalse(package.default)
        self.assertIn("games", package.note.lower(),
                      "mmulib must say what it costs")

    def test_a_suggested_build_leaves_them_out(self):
        from pistorm_imager.core.machines import Display      # noqa: PLC0415
        chosen = packages.suggested(machines.MACHINES[0], Display.NATIVE)
        self.assertNotIn("mmulib", chosen)

    def test_the_cpu_libraries_come_from_aminet_not_a_donor(self):
        #  They are freely distributable, so a card built from floppies alone
        #  can still have them - which is the whole point of offering them.
        mmulib = packages.CATALOGUE_BY_KEY["mmulib"]
        self.assertTrue(mmulib.download)
        self.assertEqual(dict(mmulib.download.items)["MMULib/Libs"], "Libs")

    def test_the_commodore_setpatch_is_not_offered_at_all(self):
        #  It was Commodore's, from a later release, and could only ever come
        #  out of a donor system - and it stopped WHDLoad games starting.
        self.assertNotIn("setpatch", packages.CATALOGUE_BY_KEY)

    def test_they_are_still_offered_for_a_machine_used_for_applications(self):
        #  Off by default is not the same as gone: the newer CPU support is
        #  a real improvement where WHDLoad is not the point.
        self.assertIn(packages.CATALOGUE_BY_KEY["mmulib"],
                      packages.in_category(packages.Category.SPEED))


class NiceToHaves(unittest.TestCase):
    """The extras that make a stock Workbench pleasant to use."""

    def test_every_package_has_a_route_onto_the_card(self):
        #  A catalogue entry with no source can never be installed, and would
        #  sit in the list doing nothing.
        for package in packages.CATALOGUE:
            with self.subTest(package.key):
                self.assertIsNotNone(
                    package.download,
                    f"{package.key} has no way of being obtained")

    def test_the_desktop_extras_are_on_by_default(self):
        #  DefIcons is most of why a stock 3.1 desktop looks bare, and a
        #  missing mouse wheel is the first thing anyone notices.
        for key in ("deficons", "freewheel"):
            self.assertTrue(packages.CATALOGUE_BY_KEY[key].default, key)

    def test_the_commodities_land_in_wbstartup(self):
        #  They have to be started at boot to do anything at all.
        #
        #  ClickToFront is not among them any more. The archive holds Bryce
        #  Nesbitt's 1987 original, whose only mode is a requester offering
        #  Install or Cancel, so in WBStartup it asked on every boot - read
        #  off a finished card, and reported. It goes to Utilities now.
        #
        #  FreeWheel arrives under a renamed copy rather than a plain item:
        #  the archive's file is FreeWheel_020 and a drive that brings its
        #  own keeps it in WBStartup as FreeWheel, so ours has to land under
        #  that name to take its place instead of running beside it.
        for key in ("deficons", "freewheel", "magicmenu", "fullpalette"):
            package = packages.CATALOGUE_BY_KEY[key]
            places = [d for _s, d in package.download.items]
            places += [d for _s, d, _new in package.download.rename]
            self.assertIn("WBStartup", places,
                          f"{key} never reaches WBStartup")

    def test_media_and_extras_are_offered_as_their_own_groups(self):
        for category, expected in ((packages.Category.MEDIA,
                                    {"amplifier", "hippoplayer",
                                     "digibooster", "ahi", "amigaamp", "lumiamp",
                                     "mintvid",
                                     "riva", "frogger", "warpjpeg",
                                     "warppng", "akgif", "lumipng",
                                     "lumiavif", "lumiwebp", "lumitiff",
                                     "lumiheic", "lumisvg", "lumibmp",
                                     "lumiico", "lumipcx", "lumipsd",
                                     "lumitga"}),
                                   (packages.Category.EXTRAS,
                                    {"dockit", "visage", "snoopdos",
                                     "kingcon", "sysinfo", "xsysinfo", "virusz",
                                     "scout", "installer", "parma",
                                     "newinstaller"})):
            keys = {p.key for p in packages.in_category(category)}
            self.assertEqual(keys, expected)

    def test_what_cannot_be_fetched_says_where_to_get_it(self):
        #  One publisher serves its archive only to a browser. That is not a
        #  reason to leave the package out, but the person has to be told,
        #  before the build rather than in the log afterwards.
        for package in packages.CATALOGUE:
            if package.download.manual:
                self.assertTrue(package.download.source,
                                f"{package.key} cannot be fetched and does "
                                f"not say where to get it")

    def test_a_package_is_not_offered_when_what_it_needs_is_not(self):
        #  A freeware adventure on a native screen: ScummVM is RTG only, so
        #  the game could be ticked and dragged ScummVM onto the card.
        from pistorm_imager.core.machines import Chipset, Display  # noqa
        lure = packages.CATALOGUE_BY_KEY["scummvm_lure"]
        self.assertFalse(lure.suits(Chipset.AGA, Display.NATIVE))
        self.assertEqual(lure.unsuited_need(Chipset.AGA, Display.NATIVE).key,
                         "scummvm")
        self.assertTrue(lure.suits(Chipset.AGA, Display.RTG_HDMI))
        self.assertIsNone(lure.unsuited_need(Chipset.AGA, Display.RTG_HDMI))

    def test_nothing_this_tool_writes_is_mounted_at_boot(self):
        #  fat95's mountlist for the SD card's boot partition went into
        #  DEVS:DOSDrivers, which AmigaOS mounts near the top of the
        #  Startup-Sequence. On a PiStorm it put a day-old file system onto
        #  Emu68's SD driver before anything else had started, and the A1200
        #  crashed at once. In an emulator the driver is not there, the mount
        #  failed quietly, and the card booted - which is how it got onto a
        #  card at all. A mountlist this tool writes is mounted when somebody
        #  asks: it goes in Storage/DOSDrivers, never DEVS:DOSDrivers.
        for package in packages.CATALOGUE:
            for item in package.download.write:
                self.assertNotEqual(
                    item.destination.lower(), "devs/dosdrivers",
                    f"{package.key} writes {item.name} where it is mounted "
                    f"at every boot")

    def test_nothing_from_emu68s_tools_holds_up_the_boot(self):
        #  WaitUntilConnected ran before the TCP/IP stack and, where the WiFi
        #  could not come up, waited for ever: the machine never reached
        #  Workbench. Emu68's tools talk to the Pi's own hardware, which an
        #  emulator does not have, so a boot check cannot prove them; anything
        #  of theirs started at boot runs in the background, where it cannot
        #  stop the machine starting.
        for package in packages.CATALOGUE:
            if package.download.path != packages.EMU68_TOOLS:
                continue
            for line in package.startup:
                word = line.strip().split(" ", 1)[0].upper()
                if word in ("IF", "ELSE", "ENDIF", "ASSIGN", ";", ""):
                    continue
                self.assertEqual(word, "RUN",
                                 f"{package.key} starts {line.strip()!r} in "
                                 f"the foreground at boot")

    def test_no_two_packages_share_a_key(self):
        keys = [p.key for p in packages.CATALOGUE]
        self.assertEqual(len(keys), len(set(keys)))


class _Recorder(Progress):
    """A progress sink that keeps what it was told, so a test can read it."""

    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def log(self, text: str = "") -> None:
        self.lines.append(text)

    def step(self, text: str = "") -> None:
        self.lines.append(text)


class ANetworkStackThatCanBeInstalled(unittest.TestCase):
    """Roadshow: an archive no code can fetch, laid out by drawer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache"
        self.cache.mkdir()
        self.addCleanup(self.tmp.cleanup)
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)
        self.package = packages.CATALOGUE_BY_KEY["roadshow"]

    def test_a_missing_archive_says_where_to_get_it(self):
        """Silence would leave a card with no stack and no explanation."""
        log = _Recorder()
        self.assertIsNone(packages.download_archive(self.package, log))
        said = " ".join(log.lines)
        self.assertIn("Roadshow-Demo-1.15.lha", said)
        self.assertIn("roadshow.apc-tcp.de", said)
        self.assertIn(str(self.cache), said)

    def test_nothing_is_downloaded_for_a_manual_package(self):
        """The publisher serves a web page to anything but a browser, and
        caching that as though it were the archive would be worse than
        having no stack at all."""
        with unittest.mock.patch.object(packages.urllib.request, "urlopen",
                                        side_effect=AssertionError("fetched")):
            self.assertIsNone(packages.download_archive(self.package,
                                                        _Recorder()))

    def test_a_cached_archive_is_used(self):
        (self.cache / "Roadshow-Demo-1.15.lha").write_bytes(b"x" * 32)
        found = packages.download_archive(self.package, _Recorder())
        self.assertEqual(found, self.cache / "Roadshow-Demo-1.15.lha")

    def test_the_archive_is_laid_out_by_drawer(self):
        """Placed by drawer name, because this code cannot read the archive
        in advance to learn where each file belongs."""
        root = Path(self.tmp.name) / "unpacked" / "Roadshow"
        for drawer in ("C", "Libs", "Devs/NetInterfaces", "S"):
            (root / drawer).mkdir(parents=True)
        (root / "C" / "AddNetInterface").write_bytes(b"x")
        (root / "Libs" / "bsdsocket.library").write_bytes(b"x")
        (root / "Roadshow.guide").write_bytes(b"x")
        (root / "Install-Roadshow").write_bytes(b"x")
        log = _Recorder()
        pairs = packages._merged(self.package, root.parent, log)
        placed = {Path(s).name: d for s, d in pairs}
        self.assertEqual(placed["C"], "C")
        self.assertEqual(placed["Libs"], "Libs")
        self.assertEqual(placed["Devs"], "Devs")
        #  Nothing is dropped: the documentation and the publisher's own
        #  installer are staged where they can be found, and reported.
        self.assertEqual(placed["Roadshow.guide"], "Storage/Install/Roadshow")
        self.assertEqual(placed["Install-Roadshow"], "Storage/Install/Roadshow")
        self.assertIn("staged", " ".join(log.lines))


class AnArchiveThatCannotBeFetchedNamesOneThatCan(unittest.TestCase):
    """A card with no TCP/IP stack is a card where no networking works.

    Being told that the one thing standing in the way is a download somebody
    else's publisher will not serve is only half the news, now that something
    else on the list does the same job and can simply be fetched. The
    alternative is found by the job it does, not by naming it, so the rule
    holds for whatever pair the catalogue grows next.
    """

    def test_the_alternative_is_offered_when_the_archive_is_missing(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, True)
        log = _Recorder()
        with unittest.mock.patch.object(packages, "cache_dir", lambda: empty):
            packages.overlays_by_package(["roadshow"], progress=log)
        said = " ".join(log.lines)
        self.assertIn("could not be fetched", said)
        self.assertIn(packages.CATALOGUE_BY_KEY["lwip"].label, said)

    def test_nothing_is_offered_where_the_archive_arrives(self):
        #  The suggestion belongs to the failure, not to the package.
        log = _Recorder()
        with unittest.mock.patch.object(packages, "fetch",
                                        lambda package, *_a, **_k:
                                        [("/nowhere/thing", "Libs")]):
            packages.overlays_by_package(["roadshow"], progress=log)
        self.assertNotIn("does the same job", " ".join(log.lines))


class TheRaspberryPisOwnEthernetSocket(unittest.TestCase):
    """A Pi 4 and a CM4 have a gigabit socket the Amiga could not reach.

    The driver for it rides in the same archive as the USB host controller
    driver, which this tool was already downloading for the USB stack, so the
    wired network cost one more entry in the catalogue.
    """

    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["genet"]

    def test_it_is_the_one_driver_every_stack_opens(self):
        """From 2.4 the archive carries a single genet.device, for netdev and
        SANA-II alike, in DEVS/ and no longer under Storage/."""
        sources = [inside for inside, _dest in self.package.download.items]
        driver = [s for s in sources if s.endswith("genet.device")]
        self.assertEqual(driver, ["DEVS/Networks/genet.device"])

    def test_it_asks_for_the_hardware_that_decides_it(self):
        #  The socket is on the Pi, and only two of the three have this one.
        for model, expected in ((machines.Pi.PI4, True),
                                (machines.Pi.CM4, True),
                                (machines.Pi.PI3, False),
                                (None, False)):
            with self.subTest(model):
                self.assertEqual(
                    self.package.suits(machines.Chipset.AGA,
                                       machines.Display.RTG_HDMI, pi=model,
                                       emu68_tag="v1.1.0-beta.1"),
                    expected)

    def test_and_the_emu68_that_can_reach_it(self):
        self.assertEqual(self.package.min_emu68, (1, 1))
        self.assertFalse(self.package.suits(
            machines.Chipset.AGA, machines.Display.RTG_HDMI,
            pi=machines.Pi.PI4, emu68_tag="v1.0.7"))

    def test_it_describes_itself_to_whatever_stack_is_installed(self):
        written = self.package.download.write
        self.assertEqual([item.name for item in written], ["genet"] * 3)
        text = written[0].text.format_map(netconf.settings())
        #  The keys the driver's own documentation gives for Roadshow.
        self.assertIn("device=genet.device", text)
        self.assertIn("configure=dhcp", text)


class TwoNetworkCardsAndAStackThatCarriesOne(unittest.TestCase):
    """Roadshow brings up every interface it is given; the bundled stack does not.

    With one interface file per card, the bundled stack brings up whichever it
    reads first and skips the other without a word - so which network the
    Amiga joined would be decided by the order of a drawer.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache"
        self.cache.mkdir()
        self.addCleanup(self.tmp.cleanup)
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)

    def written(self, chosen):
        log = _Recorder()
        pairs = packages._written(packages.CATALOGUE_BY_KEY["wifipi"],
                                 log, chosen)
        return [d + "/" + Path(s).name for s, d in pairs], " ".join(log.lines)

    def test_both_are_described_on_a_stack_that_brings_up_both(self):
        names, _said = self.written(["wifipi", "genet", "roadshow"])
        self.assertIn("Devs/NetInterfaces/wifipi", names)

    def test_the_wireless_one_gives_way_to_the_wire_on_the_other_stack(self):
        names, said = self.written(["wifipi", "genet", "lwip"])
        self.assertNotIn("Devs/NetInterfaces/wifipi", names)
        #  And says why, because a file quietly not written is the very thing
        #  that keeps going wrong here.
        self.assertIn("one interface at a time", said)

    def test_with_no_wired_socket_the_wireless_one_is_still_described(self):
        names, _said = self.written(["wifipi", "lwip"])
        self.assertIn("Devs/NetInterfaces/wifipi", names)


class TheWiredInterfaceFileIsInTheFormatOfTheStack(unittest.TestCase):
    """Roadshow and lwip-amiga each read their own interface file."""

    ROADSHOW_ONLY = ("iprequests", "writerequests", "arprequests",
                     "requiresinitdelay", "copymode", "debug", "configure")

    def text(self, chosen):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = Path(tmp.name)
        with unittest.mock.patch.object(packages, "cache_dir",
                                        lambda: cache):
            pairs = packages._written(packages.CATALOGUE_BY_KEY["genet"],
                                      _Recorder(), chosen)
        files = [(d, Path(s)) for s, d in pairs]
        self.assertEqual([d for d, _ in files], ["Devs/NetInterfaces"])
        return files[0][1].read_text("latin-1")

    def keys(self, text):
        return {line.split("=")[0].strip().lower()
                for line in text.splitlines()
                if line.strip() and line[0] not in "#;"}

    def test_roadshow_gets_its_own_keys(self):
        text = self.text(["genet", "roadshow"])
        self.assertEqual(self.keys(text), {
            "device", "unit", "configure", "debug", "iprequests",
            "writerequests", "arprequests", "requiresinitdelay", "copymode"})

    def test_with_no_stack_the_roadshow_form_is_written(self):
        self.assertIn("configure=dhcp", self.text(["genet"]))

    def test_lwip_gets_its_own_format(self):
        text = self.text(["genet", "lwip"])
        self.assertIn("DEVICE=genet.device\n", text)
        self.assertIn("UNIT=0\n", text)
        self.assertIn("ADDRESS=DHCP\n", text)

    def test_the_lwip_file_has_no_roadshow_only_keys(self):
        keys = self.keys(self.text(["genet", "lwip"]))
        self.assertEqual(keys, {"device", "unit", "address"})
        self.assertFalse(keys & set(self.ROADSHOW_ONLY))

    def test_the_lwip_file_has_no_comment_after_an_option(self):
        for line in self.text(["genet", "lwip"]).splitlines():
            if line and line[0] not in "#;":
                self.assertNotIn("#", line)
                self.assertNotIn(";", line)

    def test_the_log_says_which_form_was_left_out(self):
        log = _Recorder()
        packages._written(packages.CATALOGUE_BY_KEY["genet"], log,
                          ["genet", "lwip"])
        self.assertIn("reads its own format", " ".join(log.lines))


class WrittenOnlyWith(unittest.TestCase):
    def test_every_named_package_has_to_be_chosen(self):
        item = packages.Written("x", "d", "t", only_with=("a", "b"))
        self.assertFalse(item.wanted([]))
        self.assertFalse(item.wanted(["a"]))
        self.assertTrue(item.wanted(["a", "b", "c"]))

    def test_it_combines_with_unless(self):
        item = packages.Written("x", "d", "t", only_with=("a",),
                                unless=("b",))
        self.assertTrue(item.wanted(["a"]))
        self.assertFalse(item.wanted(["a", "b"]))
        self.assertFalse(item.wanted(["b"]))

    def test_with_neither_it_is_always_wanted(self):
        self.assertTrue(packages.Written("x", "d", "t").wanted([]))


class AStackThatCanActuallyBeFetched(unittest.TestCase):
    """Roadshow's demo has to be downloaded by hand and cuts every session at
    fifteen minutes. lwip-amiga is free, fetched with everything else, and
    installs the same bsdsocket.library the software here opens."""

    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["lwip"]

    def test_it_is_an_alternative_to_roadshow_rather_than_a_companion(self):
        #  It replaces bsdsocket.library and eight commands in C:, and there
        #  is no undo.
        other = packages.CATALOGUE_BY_KEY["roadshow"]
        self.assertTrue(self.package.role)
        self.assertEqual(self.package.role, other.role)

    def test_it_installs_the_library_everything_else_opens(self):
        placed = dict(self.package.download.items)
        self.assertEqual(placed["LIBS/bsdsocket.library"], "Libs")

    def test_the_settings_file_lands_under_the_name_the_stack_looks_for(self):
        #  The archive ships it as a .default, which the stack never reads.
        made = self.package.download.made[0]
        self.assertEqual(made.inside, "ENVARC/netstack.prefs.default")
        self.assertEqual((made.destination, made.name),
                         ("Prefs/Env-Archive", "netstack.prefs"))

    def test_the_boot_line_is_the_one_its_own_installer_writes(self):
        script = next(item for item in self.package.download.write
                      if item.name == "Network-Startup")
        self.assertIn("C:AddNetInterface DEVS:NetInterfaces/~(#?.info) QUIET",
                      script.text)
        self.assertEqual(script.destination, "S")
        #  And something has to run it.
        self.assertIn("   Execute S:Network-Startup", self.package.startup)


class SolidStateStorageOnThePciExpressSocket(unittest.TestCase):
    """The CM4 brings the Pi's PCIe lane out where a drive can be put on it.

    A Pi 4 spends the same lane on its own USB controller, so there is nowhere
    to attach one - which is why this is the one package here offered to a
    single Raspberry Pi model.
    """

    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["nvme"]

    def test_only_the_compute_module_is_offered_it(self):
        for model, expected in ((machines.Pi.CM4, True),
                                (machines.Pi.PI4, False),
                                (machines.Pi.PI3, False),
                                (None, False)):
            with self.subTest(model):
                self.assertEqual(
                    self.package.suits(machines.Chipset.AGA,
                                       machines.Display.RTG_HDMI, pi=model,
                                       emu68_tag="v1.1.0-beta.1"),
                    expected)

    def test_the_bus_it_is_found_on_comes_with_it(self):
        #  Without the PCIe library there is nothing to find the drive on, and
        #  without the interrupt library nothing to hear it answer.
        placed = dict(self.package.download.items)
        self.assertEqual(placed["LIBS/bcmpcie.library"], "Libs")
        self.assertEqual(placed["LIBS/gic400.library"], "Libs")

    def test_it_says_that_it_is_experimental(self):
        #  Its own authors warn about data loss, and a storage driver that
        #  might lose data must not be offered as though it were finished.
        self.assertIn("Experimental", self.package.note)


class AProcessorDrawerPlacedUnderItsOwnName(unittest.TestCase):
    """MintVID ships one drawer per processor, placed as Programs/MintVID."""

    def _placed(self, cpu):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "unpacked"
        for build in ("030", "040", "060"):
            (root / f"MintVID{build}").mkdir(parents=True)
            (root / f"MintVID{build}" / "MintVID").write_bytes(b"x")
            (root / f"MintVID{build}.info").write_bytes(b"i" + build.encode())
        package = packages.CATALOGUE_BY_KEY["mintvid"]
        cache = Path(tmp.name) / "cache"
        cache.mkdir()
        with unittest.mock.patch.object(packages, "cache_dir",
                                        lambda: cache), \
                unittest.mock.patch.object(packages, "download_archive",
                                           lambda *a, **k: Path("a.lha")), \
                unittest.mock.patch.object(packages, "unpack",
                                           lambda *a, **k: root):
            pairs = packages.fetch(package, _Recorder(), cpu)
        return [(Path(source), destination) for source, destination in pairs]

    def test_the_drawer_icon_sits_beside_the_drawer(self):
        for cpu, build in ((machines.Cpu.M68030, "030"),
                           (machines.Cpu.M68040, "040"),
                           (machines.Cpu.M68060, "060")):
            pairs = self._placed(cpu)
            icons = [(source, destination) for source, destination in pairs
                     if source.name.endswith(".info")]
            self.assertEqual([(s.name, d) for s, d in icons],
                             [("MintVID.info", "Programs")], build)
            self.assertEqual(icons[0][0].read_bytes(), b"i" + build.encode())

    def test_no_icon_lands_in_a_folder_named_like_an_icon(self):
        for source, destination in self._placed(machines.Cpu.M68040):
            self.assertFalse(destination.lower().endswith(".info"))


class RoadshowsRealLayout(unittest.TestCase):
    """The archive is an installer distribution, not a Workbench disk."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "cache"
        self.cache.mkdir()
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)
        self.package = packages.CATALOGUE_BY_KEY["roadshow"]
        #  As it really unpacks: one drawer, its icon beside it, and the
        #  system-shaped part another level down.
        self.root = Path(self.tmp.name) / "unpacked"
        dist = self.root / "Roadshow-Demo-1.15"
        (self.root / "Roadshow-Demo-1.15.info").parent.mkdir(parents=True,
                                                             exist_ok=True)
        for drawer in ("Workbench/C", "Workbench/Libs", "Workbench/S",
                       "Workbench/Devs/Internet", "Workbench/Storage"):
            (dist / drawer).mkdir(parents=True)
        (self.root / "Roadshow-Demo-1.15.info").write_bytes(b"i")
        (dist / "Workbench/Libs/bsdsocket.library").write_bytes(b"x")
        (dist / "Workbench/C/NetShutdown").write_bytes(b"x")
        (dist / "Workbench/S/Network-Startup").write_bytes(b"x")
        (dist / "Workbench/S/User-Startup").write_bytes(b";BEGIN Roadshow")
        (dist / "Workbench/Devs/Internet/hosts").write_bytes(b"x")
        (dist / "Workbench/Devs/Internet/routes").write_bytes(b"#")
        (dist / "Workbench/Devs/Internet/name_resolution").write_bytes(b"#")
        (dist / "Install_Roadshow").write_bytes(b"x")
        (dist / "Documentation").mkdir()

    def _placed(self):
        return packages._merged(self.package, self.root, _Recorder())

    def test_the_system_drawers_are_found_below_the_installer(self):
        placed = {Path(s).name: d for s, d in self._placed()}
        self.assertEqual(placed["C"], "C")
        self.assertEqual(placed["Libs"], "Libs")
        self.assertEqual(placed["hosts"], "Devs/Internet")
        self.assertNotIn("routes", placed)

    def test_the_socket_library_is_the_one_from_the_stack(self):
        """The whole point: Roadshow's own, not the donor's dead stub."""
        libs = [s for s, d in self._placed() if d == "Libs"]
        self.assertTrue(any((Path(s) / "bsdsocket.library").exists()
                            or Path(s).name == "bsdsocket.library"
                            for s in libs), libs)

    def test_the_cards_user_startup_is_never_replaced(self):
        """Roadshow's copy is four lines meant to be appended to the card's.
        Placing it as a file would either overwrite everything the build
        wrote there or be skipped, leaving the stack unstarted."""
        placed = self._placed()
        names = [Path(s).name for s, d in placed if d == "S"]
        self.assertIn("Network-Startup", names)
        self.assertNotIn("User-Startup", names)
        #  The lines are added the way every other package adds them.
        self.assertIn("   Execute S:Network-Startup", self.package.startup)

    def test_an_interface_for_this_machine_is_written(self):
        """Every template in the archive is for other people's hardware.

        The file describing the card is written by the package that installs
        the card, not by the stack: whichever stack is on the card reads the
        same drawer, and a machine with two network cards needs a file for
        each of them.
        """
        device = packages.CATALOGUE_BY_KEY["wifipi"]
        pairs = packages._written(device, _Recorder(), ["wifipi"])
        written = [s for s, d in pairs if d == "Devs/NetInterfaces"]
        self.assertEqual(len(written), 1)
        text = Path(written[0]).read_text()
        self.assertIn("device=wifipi.device", text)
        self.assertIn("configure=dhcp", text)

    def test_the_installer_and_docs_are_staged_once(self):
        staged = [Path(s).name for s, d in self._placed()
                  if d.startswith("Storage/Install")]
        self.assertIn("Install_Roadshow", staged)
        self.assertIn("Documentation", staged)
        #  The Workbench drawer is placed, so it must not be staged as well.
        self.assertNotIn("Workbench", staged)


class FinishRunsOncePerBuild(unittest.TestCase):
    """finish() is called for every tree a build copies, and a build copies
    many. Writing the same file twice does not warn - it ends the build."""

    class _Target:
        def __init__(self):
            self.written: list[str] = []

        def makedirs(self, path):
            return path

        def write_file(self, parent, name, data, *, protect=0,
                       check_existing=True, **kw):
            where = f"{parent}/{name}"
            if check_existing and where in self.written:
                raise RuntimeError(f"{name} already exists")
            self.written.append(where)

    def _fixer(self):
        fixer = compat.Compatibility(Progress(), enabled=True)
        fixer.native = True
        fixer.rtg = True
        fixer._rtg_screenmode = None
        fixer._stored_monitors = {}
        return fixer

    def test_the_display_scripts_are_written_once(self):
        fixer, target = self._fixer(), self._Target()
        for _ in range(4):                       # as many trees as a card has
            fixer.finish(target, Progress())
        self.assertEqual(
            [w for w in target.written if "PiStorm-Use-HDMI" in w],
            ["S/PiStorm-Use-HDMI"])


class TheFfsWarningIsAboutFfs(unittest.TestCase):
    """A PFS3 volume is meant to be larger than FFS can manage; saying it is
    unsafe sends people shrinking a partition that was right all along."""

    def test_pfs3_is_not_warned_about(self):
        """PFS3's flag byte reads as FFS, so the family has to be checked."""
        from pistorm_imager.core import amigafs
        pfs3 = rdb.parse_dostype("PFS3")
        self.assertTrue(amigafs.is_ffs(pfs3))
        self.assertFalse(amigafs.is_dos_family(pfs3))

    def test_ffs_still_is(self):
        from pistorm_imager.core import amigafs
        self.assertTrue(amigafs.is_dos_family(amigafs.DOSTYPE_FFS_INTL))
        self.assertTrue(amigafs.is_ffs(amigafs.DOSTYPE_FFS_INTL))


class TheGraphicsPassSeesTheWholeCard(unittest.TestCase):
    """It used to decide after the first tree copied, and by path only."""

    def _fixer(self, **kw):
        fixer = compat.Compatibility(Progress(), enabled=True, **kw)
        return fixer

    def test_it_no_longer_finishes_after_every_tree(self):
        """A volume is filled from many trees; deciding after the first meant
        deciding before the packages were on it at all."""
        self.assertFalse(compat.Compatibility.finish_with_each_tree)

    def test_a_chosen_package_counts_as_an_install(self):
        """A package overlay is copied *to* Libs/Picasso96, so the paths the
        pass is offered never name Picasso96 and it saw nothing."""
        fixer = self._fixer()
        self.assertFalse(fixer._picasso_installed)
        fixer.expect_picasso()
        self.assertTrue(fixer._picasso_installed)

    def test_the_builder_declares_it_from_the_chosen_packages(self):
        from pistorm_imager.core import builder
        config = builder.BuildConfig(target="/tmp/x.img",
                                     package_keys=["picasso96", "whdload"])
        self.assertTrue(builder._make_fixer(config, Progress())
                        ._picasso_installed)
        without = builder.BuildConfig(target="/tmp/x.img",
                                      package_keys=["whdload"])
        self.assertFalse(builder._make_fixer(without, Progress())
                         ._picasso_installed)


class RulesAreAboutWhereAFileLands(unittest.TestCase):
    """A rule naming Storage or Picasso96 has to match the card's path.

    The floppies and the packages are copied into a destination, and the path
    offered to the compatibility pass used to be relative to the source, so
    the Storage floppy's Monitors/PAL never looked like Storage/Monitors/PAL
    and no rule about Storage ever fired.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "storage-floppy"
        (self.source / "Monitors").mkdir(parents=True)
        (self.source / "Monitors" / "PAL").write_bytes(b"PAL" * 64)
        (self.source / "Monitors" / "PAL.info").write_bytes(b"i" * 32)

    def test_a_stored_monitor_is_recognised_through_its_destination(self):
        fixer = compat.Compatibility(Progress(), enabled=True, native=True)
        for name in ("PAL", "PAL.info"):
            data = (self.source / "Monitors" / name).read_bytes()
            fixer.offer(f"Storage/Monitors/{name}", data)
        self.assertIn("pal", fixer._stored_monitors)

    def test_the_source_path_alone_is_not_enough(self):
        """Which is what the copy used to pass, and why nothing matched."""
        fixer = compat.Compatibility(Progress(), enabled=True, native=True)
        fixer.offer("Monitors/PAL", b"PAL" * 64)
        self.assertEqual(fixer._stored_monitors, {})


class StagingIsNotInstalling(unittest.TestCase):
    """A copy waiting in Storage/Install has not been installed."""

    def test_the_installed_driver_counts(self):
        fixer = compat.Compatibility(Progress(), enabled=True, rtg=True)
        fixer.offer("Libs/Picasso96/rtg.library", b"x")
        self.assertTrue(fixer._picasso_installed)

    def test_the_staged_archive_does_not(self):
        fixer = compat.Compatibility(Progress(), enabled=True, rtg=True)
        fixer.offer("Storage/Install/Picasso96/Install-Picasso96", b"x")
        self.assertFalse(fixer._picasso_installed)

    def test_a_chosen_package_still_does(self):
        """Which is how a build knows before anything has been copied."""
        fixer = compat.Compatibility(Progress(), enabled=True, rtg=True)
        fixer.expect_picasso()
        self.assertTrue(fixer._picasso_installed)


class TheDisksFillWhatAnImportedDriveLacks(unittest.TestCase):
    """A drive can boot and still bring no operating system. ClassicWB's
    carries no C:LoadWB, no C:IPrefs and no workbench.library, because those
    are Commodore's, and its first boot asks for a Workbench disk to copy
    them from. The two used to be refused together, which left no way to
    build that card at all."""

    def _config(self, **kw):
        from pistorm_imager.core import builder
        spec = builder.AmigaPartitionSpec(name="DH0", bootable=True,
                                          size=1024 ** 3,
                                          content_hdf="/somewhere/System.hdf")
        return builder.BuildConfig(target="/tmp/card.img",
                                   amiga_partitions=[spec], **kw)

    def test_a_drive_and_the_disks_together_are_allowed(self):
        problems = self._config(install_amigaos=True,
                                adf_folder="/somewhere").validate()
        self.assertFalse([p for p in problems if "Choose one" in p])

    def test_but_the_disks_have_to_be_somewhere(self):
        problems = self._config(install_amigaos=True, adf_folder="").validate()
        self.assertTrue([p for p in problems
                         if "Workbench disk images" in p], problems)


class TheLayoutMustFitTheCard(unittest.TestCase):
    """Nothing checked that the drives fit the size asked for, so a layout
    larger than the image was accepted and laid out past the end of it."""

    def _config(self, image_gib, sizes):
        from pistorm_imager.core import builder
        from pistorm_imager.core.util import GIB
        parts = []
        for index, size in enumerate(sizes):
            parts.append(builder.AmigaPartitionSpec(
                name=f"DH{index}", bootable=index == 0,
                size=None if size is None else int(size * GIB)))
        return builder.BuildConfig(target="/tmp/card.img",
                                   image_size=int(image_gib * GIB),
                                   boot_size=512 * 1024 ** 2,
                                   amiga_partitions=parts)

    def _fit_problems(self, config):
        return [p for p in config.validate()
                if "more than the" in p or "too small to be a drive" in p]

    def test_a_layout_larger_than_the_card_is_refused(self):
        problems = self._fit_problems(self._config(16, [10, 30]))
        self.assertTrue(problems, "an over-sized layout was accepted")
        self.assertIn("24.50 GiB more", problems[0])

    def test_the_units_trap_is_explained(self):
        """125G is 125 GiB; a card sold as 125 GB is smaller than that."""
        self.assertIn("'125GB'", self._fit_problems(self._config(16, [10, 30]))[0])

    def test_a_layout_that_fits_is_accepted(self):
        self.assertEqual(self._fit_problems(self._config(64, [10, 20, 10])), [])

    def test_the_boot_partition_counts(self):
        """A card exactly filled by its drives has no room for the boot
        partition, which is where Emu68 itself lives."""
        self.assertTrue(self._fit_problems(self._config(16, [16])))

    def test_no_room_left_for_the_flexible_drive(self):
        problems = self._fit_problems(self._config(16, [15.49, None]))
        self.assertTrue(problems)
        self.assertIn("too small to be a drive", problems[0])


class RTGIsInstalledFromItsOwnArchive(unittest.TestCase):
    """No part of RTG is scavenged from the drive being built on.

    Renaming the *emulator's* Picasso96 monitor made a card that would not
    boot: a software error in VideoCore, which was that monitor bringing the
    board up against the rtg.library the donor happened to carry. The lesson
    was read as "do not supply a monitor", and the result was a feature that
    worked or did not depending on where the drive came from - build on
    ClassicWB, which has no monitor to adapt, and the card got VideoCore.card
    in LIBS: with nothing able to load it.

    The cause was the foreign library, not the monitor. Picasso96 now brings
    its own API library, monitor and settings from its own archive, and the
    two have to travel together: a monitor without the library beside it is
    the original failure.
    """

    def _taken(self):
        package = packages.CATALOGUE_BY_KEY["picasso96"]
        return [source for source, _dest in package.download.items]

    def test_the_monitor_never_travels_without_its_library(self):
        taken = self._taken()
        monitor = [t for t in taken if t.endswith("Devs/Monitors/Picasso96")]
        library = [t for t in taken if t.endswith("Picasso96API.library")]
        self.assertEqual(bool(monitor), bool(library),
                         "a monitor brings the board up, and it must be the "
                         "library shipped with it that receives it - not "
                         f"whatever the drive already had: {taken}")

    def test_everything_it_needs_comes_from_the_archive(self):
        landed = {dest + "/" + Path(src).name
                  for src, dest in packages.CATALOGUE_BY_KEY[
                      "picasso96"].download.items}
        landed |= {dest + "/" + new for _src, dest, new
                   in packages.CATALOGUE_BY_KEY["picasso96"].download.rename}
        for path in ("Libs/Picasso96API.library", "Devs/Monitors/Picasso96",
                     "Devs/Picasso96Settings"):
            self.assertIn(path, landed)

    def test_the_note_says_it_is_installed_not_staged(self):
        package = packages.CATALOGUE_BY_KEY["picasso96"]
        self.assertIn("Installed", package.note)
        self.assertIn("Storage/Install", package.note,
                      "the full archive is still there for the extras")

    def test_an_adapted_system_still_has_its_monitor_retargeted(self):
        """A system that already had one is a different case: it is being
        moved to this board, not given a board it never had."""
        fixer = compat.Compatibility(Progress(), enabled=True, rtg=True)
        fixer.offer("Devs/Monitors/uaegfx", b"monitor")
        self.assertTrue(fixer.skip("Devs/Monitors/uaegfx"))
        self.assertEqual(fixer.monitor_file, b"monitor")


class TheTrapdoorSwitchReachesTheCard(unittest.TestCase):
    """The switch and the cmdline option are one fact, not two.

    ``move_slow_to_chip`` is what turns a 512K trapdoor expansion into the
    second half of a megabyte of chip RAM. It used to reach cmdline.txt only
    when the quick setup was applied, so a setup loaded with the switch on and
    the option missing built a card without it - and the switch on screen
    still said it was on.
    """

    def test_the_machine_option_is_added_and_removed_by_the_switch(self):
        from pistorm_imager.ui.window import merge_cmdline
        self.assertEqual(merge_cmdline("move_slow_to_chip", ""),
                         "move_slow_to_chip")
        #  Turned off, it goes; anything typed by hand stays.
        self.assertEqual(merge_cmdline("", "move_slow_to_chip sd.verbose=1"),
                         "sd.verbose=1")
        self.assertEqual(
            merge_cmdline("move_slow_to_chip", "sd.verbose=1").split(),
            ["move_slow_to_chip", "sd.verbose=1"])

    def test_a_machine_with_no_trapdoor_never_gets_it(self):
        from pistorm_imager.core import machines
        for machine in machines.MACHINES:
            options = machines.boot_options(machine, machines.Display.NATIVE,
                                            trapdoor_to_chip=True)
            if not machine.trapdoor_ram:
                self.assertNotIn("move_slow_to_chip", options.extra_cmdline,
                                 f"{machine.key} has no trapdoor RAM")

    def test_the_ecs_a500_does_get_it(self):
        from pistorm_imager.core import machines
        machine = next(m for m in machines.MACHINES if m.key == "a500ecs")
        options = machines.boot_options(machine, machines.Display.NATIVE,
                                        trapdoor_to_chip=True)
        self.assertIn("move_slow_to_chip", options.extra_cmdline)


class ChosenSoftwareCanDisplaceWhatIsAlreadyThere(unittest.TestCase):
    """The file system creates files and never overwrites them.

    So whichever copy lands first wins, and the order the build happened to
    run in decided it: a drive imported from an image kept its own years-old
    WHDLoad and the current release the user had ticked was skipped. Which
    copy wins is the user's choice now, and it is made before the drive is
    filled, because afterwards is too late.
    """

    def fixer(self, displace=()):
        from pistorm_imager.core import compat                 # noqa: PLC0415
        c = compat.Compatibility(Progress())
        c.displace(displace)
        return c

    def test_the_package_can_still_write_the_file_it_claimed(self):
        """The whole point, and it was broken end to end.

        Displacing refuses a path while the drive is being filled so the
        package that claimed it can have the name. The package's own files go
        on through the same pass, so leaving it switched on refused those too
        and the file landed nowhere. Whole drawers were unaffected, which is
        what made a card look like a packaging problem rather than this.
        """
        from pistorm_imager.core import amigaos, builder, rdb  # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-claim-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "WHDLoad").write_bytes(b"the current release")

        image = folder / "drive.hdf"
        size = 8 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            fixer = compat.Compatibility(Progress())
            fixer.displace(["C/WHDLoad"])
            #  What the fill would have done: refuse the drive's older copy.
            self.assertTrue(fixer.skip("C/WHDLoad"))
            fixer.stop_displacing()
            spec = builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0,
                overlays=[(str(folder / "WHDLoad"), "C")])
            builder._apply_overlays(volume, spec, fixer, Progress())
            volume.close()

        with open(image, "rb") as handle:
            from pistorm_imager.core import pfs3               # noqa: PLC0415
            back = pfs3.Pfs3Volume(handle, 0)
            entry = back.find("C/WHDLoad")
            self.assertIsNotNone(entry, "the package's own file never landed")
            self.assertEqual(back.read_file(entry), b"the current release")

    def test_a_path_a_package_will_supply_is_refused(self):
        c = self.fixer(["C/WHDLoad"])
        self.assertTrue(c.skip("C/WHDLoad"))

    def test_the_match_ignores_case_as_the_amiga_does(self):
        c = self.fixer(["C/WHDLoad"])
        self.assertTrue(c.skip("c/whdload"))

    def test_everything_else_is_left_alone(self):
        c = self.fixer(["C/WHDLoad"])
        self.assertFalse(c.skip("C/WHDLoadCD32"))
        self.assertFalse(c.skip("Libs/icon.library"))

    def test_it_holds_even_with_the_compatibility_pass_switched_off(self):
        #  This is not a compatibility fix; it is the user's own choice.
        from pistorm_imager.core import compat                 # noqa: PLC0415
        c = compat.Compatibility(Progress(), enabled=False)
        c.displace(["C/WHDLoad"])
        self.assertTrue(c.skip("C/WHDLoad"))

    def test_a_drawer_needs_its_name_free_of_a_file(self):
        #  ClassicWB keeps Visage as a file in Utilities; this build wants a
        #  drawer of that name there, and the collision ended an hour-long
        #  build outright. The copy only ever asks about files, so refusing
        #  the name can never take out a drawer of the same name.
        from pistorm_imager.core import builder                # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-drawer-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "Visage").mkdir()
        paths = builder._landing_paths([(str(folder / "Visage"),
                                         "Utilities/Visage")])
        self.assertEqual(list(paths), ["Utilities/Visage"])
        self.assertTrue(self.fixer(paths).skip("Utilities/Visage"))

    def test_a_drawer_going_to_the_volume_root_displaces_nothing(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-root-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "Stuff").mkdir()
        self.assertEqual(
            builder._landing_paths([(str(folder / "Stuff"), "")]), {})

    def test_a_drawers_contents_are_never_displaced_one_by_one(self):
        #  A drawer is merged into whatever is there. Only its own name is
        #  claimed - refusing the files inside it would take out the drive's
        #  contents along with them.
        from pistorm_imager.core import builder                # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-land-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "WHDLoad").write_bytes(b"x")
        (folder / "Patterns").mkdir()
        (folder / "Patterns" / "one.iff").write_bytes(b"x")
        paths = builder._landing_paths([(str(folder / "WHDLoad"), "C"),
                                        (str(folder / "Patterns"), "Prefs")])
        self.assertEqual(sorted(paths), ["C/WHDLoad", "Prefs"])
        keeps = self.fixer(paths)
        self.assertFalse(keeps.skip("Prefs/one.iff"),
                         "a file inside the drawer must survive")
        self.assertFalse(keeps.skip("Prefs/Env-Archive/Sys/anything"),
                         "and so must everything else already under it")

    def test_a_newer_system_file_is_kept_over_an_older_package_copy(self):
        #  AmigaOS 3.2 carries picture.datatype 47.5; a package bringing 43.41
        #  under the same name must not put the older one over it. The
        #  versions are read structurally, so an ID string that does not
        #  name its kind - "picture 43.41" - still compares.
        from pistorm_imager.core import builder                # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-newer-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "picture.datatype").write_bytes(_resident(43, 41, b"picture"))
        paths = builder._landing_paths([(str(folder / "picture.datatype"),
                                         "Classes/DataTypes")])
        fixer = self.fixer(paths)
        landed = "Classes/DataTypes/picture.datatype"
        fixer.offer(landed, _resident(47, 5, b"picture"))
        self.assertFalse(fixer.skip(landed),
                         "the system's newer copy is kept")
        fixer.offer(landed, _resident(40, 4, b"picture"))
        self.assertTrue(fixer.skip(landed),
                        "an older system copy still gives way to the package")
        fixer.offer(landed, b"no version at all")
        self.assertTrue(fixer.skip(landed),
                        "and one that cannot be compared gives way, as before")

    def test_a_package_binary_with_no_version_does_not_replace_a_versioned_one(self):
        #  akGIF's descriptor states no version; AmigaOS 3.2's GIF says 47.1.
        from pistorm_imager.core import builder                # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-unversioned-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "GIF").write_bytes(b"FORM\x00\x00\x00\x20DTYPNAME\0GIF")
        (folder / "Notes").write_bytes(b"just text")
        paths = builder._landing_paths([(str(folder / "GIF"), "Devs/DataTypes"),
                                        (str(folder / "Notes"), "S")])
        fixer = self.fixer(paths)
        fixer.offer("Devs/DataTypes/GIF", b"FORM....DTYPFVER$VER: GIF 47.1 (1.1.21)")
        self.assertFalse(fixer.skip("Devs/DataTypes/GIF"),
                         "the system's versioned descriptor is kept")
        fixer.offer("S/Notes", b"$VER: Notes 1.0")
        self.assertTrue(fixer.skip("S/Notes"),
                        "text the package replaces is still replaced")

    def test_a_card_that_imports_nothing_has_no_clash_to_settle(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        spec = builder.AmigaPartitionSpec("DH0", None, "PFS3", True, 0)
        self.assertFalse(builder._boot_drive_is_filled(
            builder.BuildConfig(target="/tmp/x", amiga_partitions=[spec])))

    def test_a_card_whose_boot_drive_comes_from_an_image_does(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        spec = builder.AmigaPartitionSpec("DH0", None, "PFS3", True, 0,
                                          content_hdf="/some/System.hdf")
        self.assertTrue(builder._boot_drive_is_filled(
            builder.BuildConfig(target="/tmp/x", amiga_partitions=[spec])))

    def test_keeping_the_drives_own_copy_is_the_default_off_switch(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        #  On by default - ticking a package means wanting that release - but
        #  it is a switch, and off means the drive's copy is kept.
        self.assertTrue(builder.BuildConfig(target="/tmp/x")
                        .replace_older_software)


class TheDrivesUserStartupIsKeptAndAddedTo(unittest.TestCase):
    """A drive being imported brings its own S:User-Startup.

    This file system creates files and never overwrites them, so the lines
    the chosen packages need could not be added: the build said
    "S:User-Startup already exists; left alone" and FBlit, FText, Birdie and
    BlazeWCP went onto the card as programs that were never run. Read off a
    finished card, where every one of their lines was absent.
    """

    def test_the_drive_keeps_its_own_file_and_our_lines_follow(self):
        from pistorm_imager.core import amigaos, builder, rdb, pfs3  # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-startup-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        theirs = b";ClassicWB User-Startup\nExecute S:Assign-Startup\n"

        image = folder / "drive.hdf"
        size = 8 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            fixer = compat.Compatibility(Progress())
            fixer.keep_user_startup()
            #  What the copy does when it meets the drive's own file.
            fixer.offer("S/User-Startup", theirs)
            self.assertTrue(fixer.skip("S/User-Startup"),
                            "the drive's copy must be held back")
            self.assertEqual(fixer.kept_user_startup, theirs)
            config = builder.BuildConfig(target="/tmp/x",
                                         package_keys=["fblit"])
            builder._write_user_startup(volume, config, Progress(),
                                        fixer.kept_user_startup)
            volume.close()

        with open(image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            entry = back.find("S/User-Startup")
            self.assertIsNotNone(entry, "no S:User-Startup was written")
            text = back.read_file(entry).decode("latin-1")
        self.assertIn("Execute S:Assign-Startup", text,
                      "the drive's own setup was lost")
        self.assertIn("C:FBlit", text,
                      "the package's line never reached the card")
        self.assertLess(text.index("Assign-Startup"), text.index("C:FBlit"),
                        "ours must come after theirs")

    def written(self, keys, boot="") -> str:
        from pistorm_imager.core import amigaos, builder, rdb, pfs3  # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-startup-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        image = folder / "drive.hdf"
        size = 8 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            config = builder.BuildConfig(target="/tmp/x", package_keys=keys)
            builder._write_user_startup(volume, config, Progress(),
                                        boot=boot)
            volume.close()
        with open(image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            return back.read_file(back.find("S/User-Startup")).decode(
                "latin-1")

    def test_no_package_line_can_stop_the_boot(self):
        """CardPatch on the 3.2 ROM returns 10, and the boot stopped at a
        Shell before LoadWB. Every line any package adds runs where no
        failure ends the script - the whole catalogue, not CardPatch."""
        keys = [p.key for p in packages.CATALOGUE if p.startup]
        lines = [line.strip() for line in self.written(keys).splitlines()]
        start = lines.index("FailAt 21")
        end = len(lines) - 1 - lines[::-1].index("FailAt 10")
        ours = lines[lines.index(
            "; Added by the PiStorm imager for the software you chose.") + 1:]
        self.assertEqual(ours[0], "FailAt 21")
        self.assertEqual(ours[-1], "FailAt 10")
        self.assertLess(start, end)

    def test_the_drive_s_own_fail_level_is_put_back(self):
        """PiMiga runs User-Startup at 21; lowering it would change the
        rest of its boot."""
        pimiga = "FailAt 21\nExecute S:User-Startup\nLoadWB\n"
        text = self.written(["cardpatch"], boot=pimiga)
        self.assertNotIn("FailAt 10", text)
        stock = "FailAt 10\nIF EXISTS S:User-Startup\n  Execute S:User-Startup\nEndIF\n"
        text = self.written(["cardpatch"], boot=stock)
        self.assertTrue(text.rstrip().endswith("FailAt 10"))

    def test_nothing_is_held_back_when_no_package_needs_a_line(self):
        fixer = compat.Compatibility(Progress())
        fixer.offer("S/User-Startup", b"theirs")
        self.assertFalse(fixer.skip("S/User-Startup"))

    def test_a_card_with_no_drive_to_import_still_gets_its_lines(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x", package_keys=["fblit"])
        self.assertIn("C:FBlit >NIL:", builder._package_startup_lines(config))


class TheCacheRemembersWhereItGotThings(unittest.TestCase):
    """Two publishers can serve the same file name.

    Moving WHDLoad from Aminet to its author's site changed nothing at all,
    because both serve "WHDLoad_usr.lha" and the cache is keyed on the name -
    so cards went on being built from a 2007 archive already in the cache
    while the catalogue said 20.0. Found by reading the version string off a
    finished card.
    """

    def setUp(self):
        self.cache = Path(tempfile.mkdtemp(prefix="pistorm-cache-"))
        self.addCleanup(shutil.rmtree, self.cache, ignore_errors=True)
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)
        self.fetched = []

    def package(self, url, manual=False):
        return packages.Package("x", "X", "d", download=packages.Download(
            url, manual=manual))

    def fake_download(self, url, target):
        """Stand in for the network: record the call, write the file."""
        self.fetched.append(url)
        target.write_bytes(b"from " + url.encode())

    def run_fetch(self, package):
        #  Only the caching decision is under test, not the transfer.
        with unittest.mock.patch.object(
                packages, "_transfer",
                side_effect=self.fake_download, create=True):
            return packages.download_archive(package, Progress())

    def test_a_copy_from_the_same_place_is_reused(self):
        name = self.cache / "Thing.lha"
        name.write_bytes(b"cached")
        name.with_name("Thing.lha.source").write_text(
            "https://example.test/Thing.lha\n")
        got = packages.download_archive(
            self.package("https://example.test/Thing.lha"), Progress())
        self.assertEqual(got.read_bytes(), b"cached")

    def test_a_copy_from_somewhere_else_is_not_reused(self):
        name = self.cache / "Thing.lha"
        name.write_bytes(b"the old one")
        name.with_name("Thing.lha.source").write_text(
            "https://aminet.test/Thing.lha\n")
        #  No network here, so the fetch fails and returns None - but the
        #  point is that it *tried* rather than handing back the old file.
        got = packages.download_archive(
            self.package("https://nowhere.invalid/Thing.lha"), Progress())
        self.assertIsNone(got)

    def test_a_copy_of_unrecorded_origin_is_not_trusted(self):
        (self.cache / "Thing.lha").write_bytes(b"who knows")
        got = packages.download_archive(
            self.package("https://nowhere.invalid/Thing.lha"), Progress())
        self.assertIsNone(got)

    def test_an_archive_supplied_by_hand_is_always_kept(self):
        #  Nothing can fetch these, so provenance is not ours to check and
        #  refusing the cache would leave the package out altogether.
        (self.cache / "Thing.lha").write_bytes(b"put here by the user")
        got = packages.download_archive(
            self.package("https://nowhere.invalid/Thing.lha", manual=True),
            Progress())
        self.assertEqual(got.read_bytes(), b"put here by the user")


class TheUnpackedTreeFollowsTheArchive(unittest.TestCase):
    """The same trap as the archive cache, one level down.

    Fetching a newer archive is no use if what was unpacked from the old one
    is handed back. Every package was correctly re-downloaded and then
    installed from the tree unpacked hours earlier, so a card came out
    carrying WHDLoad 16.8 while the archive sitting beside it was 20.0.
    """

    def setUp(self):
        self.cache = Path(tempfile.mkdtemp(prefix="pistorm-unpack-"))
        self.addCleanup(shutil.rmtree, self.cache, ignore_errors=True)
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)

    def prepared(self, archive_newer: bool):
        archive = self.cache / "Thing.lha"
        archive.write_bytes(b"an archive")
        tree = self.cache / "Thing.unpacked"
        tree.mkdir()
        (tree / "from-the-old-archive").write_bytes(b"stale")
        stamp = archive.stat().st_mtime
        os.utime(archive, (stamp + 10, stamp + 10) if archive_newer
                 else (stamp - 10, stamp - 10))
        return archive, tree

    def test_a_tree_older_than_its_archive_is_thrown_away(self):
        archive, tree = self.prepared(archive_newer=True)
        packages.unpack(archive, Progress())
        self.assertFalse((tree / "from-the-old-archive").exists(),
                         "the stale tree was handed back again")

    def test_a_tree_newer_than_its_archive_is_kept(self):
        #  The ordinary case: unpacking wrote the tree after the download.
        archive, tree = self.prepared(archive_newer=False)
        got = packages.unpack(archive, Progress())
        self.assertEqual(got, tree)
        self.assertTrue((tree / "from-the-old-archive").exists())


class IgameIsToldWhereTheGamesAre(unittest.TestCase):
    """iGame keeps the drawers it scans in collections.prefs, and ships none.

    Installed cleanly from Aminet it came up with nothing to scan, so "Scan
    Repositories" found nothing and the list stayed empty - on a card whose
    drives were full of games. The build knows which drives it filled.
    """

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="pistorm-repos-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def config(self, partitions, keys=("igame",)):
        from pistorm_imager.core import builder                # noqa: PLC0415
        return builder.BuildConfig(target="/tmp/x.img",
                                   amiga_partitions=partitions,
                                   package_keys=list(keys))

    def part(self, name, volume, folder="", bootable=False):
        from pistorm_imager.core import builder                # noqa: PLC0415
        return builder.AmigaPartitionSpec(name, None, "PFS3", bootable, 0,
                                          content_folder=folder,
                                          volume_name=volume)

    def written(self, config):
        """What the first launcher is told to scan."""
        from pistorm_imager.core import builder                # noqa: PLC0415
        pairs = [p for p in builder._igame_instances(config, Progress(), [],
                                                packages.CATALOGUE_BY_KEY["igame"])
                 if p[0].endswith("collections.prefs")]
        if not pairs:
            return None
        return Path(pairs[0][0]).read_text()

    def test_the_whdload_drawer_is_named_when_it_is_there(self):
        games = self.folder / "games"
        (games / "WHDLoad").mkdir(parents=True)
        text = self.written(self.config([
            self.part("DH0", "Workbench", bootable=True),
            self.part("DH1", "Games", str(games))]))
        self.assertEqual(text, "[Default]\nGames:WHDLoad\n\n")

    def test_the_drive_itself_when_there_is_no_whdload_drawer(self):
        demos = self.folder / "demos"
        demos.mkdir(parents=True)
        text = self.written(self.config([
            self.part("DH0", "Workbench", bootable=True),
            self.part("DH1", "Demos", str(demos))]))
        self.assertEqual(text, "[Default]\nDemos:\n\n")

    def test_a_drive_this_build_did_not_fill_is_not_named(self):
        #  Pointing iGame at a drawer that is not there is exactly what the
        #  donor's own list did, and it is no better written by us.
        text = self.written(self.config([
            self.part("DH0", "Workbench", bootable=True),
            self.part("DH1", "Work")]))
        self.assertIsNone(text)

    def test_nothing_is_written_when_igame_was_not_chosen(self):
        games = self.folder / "g2"
        (games / "WHDLoad").mkdir(parents=True)
        self.assertIsNone(self.written(self.config(
            [self.part("DH1", "Games", str(games))], keys=("whdload",))))

    def test_it_lands_beside_igame(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        games = self.folder / "g3"
        (games / "WHDLOAD").mkdir(parents=True)
        pairs = builder._igame_instances(self.config([
            self.part("DH1", "Games", str(games))]), Progress(), [],
            packages.CATALOGUE_BY_KEY["igame"])
        self.assertEqual(pairs[0][1], "Programs/iGame")
        self.assertTrue(pairs[0][0].endswith("collections.prefs"))


class SoftwareThatNeedsTheBootScriptIsLeftOut(unittest.TestCase):
    """PeterK's icon.library boot-looped a card on real hardware.

    It only works if a line goes into S:Startup-Sequence to soft-kick it over
    the one in ROM. A distribution that carries its own boot script has that
    script written out verbatim, so the line never lands - and the library
    then sits in LIBS: where DefIcons, which asks for icon.library 44, makes
    AmigaOS load it after Workbench has already started on the ROM's v40.
    """

    class Fixer:
        def __init__(self, own_startup):
            self.writes_its_own_startup = own_startup

    def pairs(self):
        return [("/tmp/x/icon.library", "Libs"), ("/tmp/x/WHDLoad", "C")]

    def config(self, keys):
        from pistorm_imager.core import builder                # noqa: PLC0415
        return builder.BuildConfig(target="/tmp/x", package_keys=list(keys))

    def test_it_is_dropped_when_the_drive_brings_its_own_boot_script(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        kept = builder._drop_what_needs_the_boot_script(
            self.pairs(), self.config(["iconlib", "whdload"]),
            self.Fixer(True), Progress())
        self.assertEqual([Path(s).name for s, _d in kept], ["WHDLoad"])

    def test_it_is_installed_when_the_boot_script_is_ours_to_edit(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        kept = builder._drop_what_needs_the_boot_script(
            self.pairs(), self.config(["iconlib", "whdload"]),
            self.Fixer(False), Progress())
        self.assertEqual(len(kept), 2)

    def test_everything_else_is_untouched_either_way(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        kept = builder._drop_what_needs_the_boot_script(
            self.pairs(), self.config(["whdload"]), self.Fixer(True),
            Progress())
        self.assertEqual(len(kept), 2)

    def test_the_warning_names_the_package_and_why(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        said = []

        class Loud(Progress):
            def log(self, message):
                said.append(message)

        builder._drop_what_needs_the_boot_script(
            self.pairs(), self.config(["iconlib"]), self.Fixer(True), Loud())
        joined = " ".join(said)
        self.assertIn("icon.library", joined)
        self.assertIn("S:Startup-Sequence", joined)


class TwoPackagesDoingOneJobAreAlternatives(unittest.TestCase):
    """Ticking a second icon set is rarely what anybody means.

    A role names the job, and two packages sharing one are alternatives that
    patch the same part of Workbench. The catalogue is deliberately sparing
    with these: three module players on one card is a preference, not a
    conflict, and a false clash would nag about a choice that is fine.
    """

    def test_the_two_default_icon_systems_share_a_role(self):
        deficons = packages.CATALOGUE_BY_KEY["deficons"]
        newicons = packages.CATALOGUE_BY_KEY["newicons"]
        self.assertTrue(deficons.role)
        self.assertEqual(deficons.role, newicons.role)

    def test_things_that_happily_coexist_have_no_role(self):
        for key in ("amplifier", "hippoplayer", "digibooster", "whdload",
                    "lha", "netsurf", "snoopdos", "sysinfo"):
            self.assertEqual(packages.CATALOGUE_BY_KEY[key].role, "",
                             f"{key} does not exclude anything")

    def test_a_role_never_names_only_one_package(self):
        """A role with a single member could never raise a question."""
        from collections import Counter                       # noqa: PLC0415
        counted = Counter(p.role for p in packages.CATALOGUE if p.role)
        alone = [role for role, n in counted.items() if n < 2]
        self.assertEqual(alone, [], f"roles with nothing to clash with: {alone}")


class SysInfoIsTheCurrentRelease(unittest.TestCase):
    """Aminet still carries a patch for a guru in SysInfo 4.0, which makes
    the package look unsafe at a glance.

    Its own history records the fix twice over, in 4.3 and again in 4.4, and
    4.4 is what the address used here serves, so the patch is not needed.
    This class was called ...SurvivesNoFpu, on the belief that a PiStorm is
    the FPU-less 68040 that bug needs. It is not - see
    TheFpuExplanationWasWrong - and taking the current release rather than
    the oldest one that runs is the right choice either way.
    """

    def test_it_comes_from_the_address_that_serves_the_current_release(self):
        download = packages.CATALOGUE_BY_KEY["sysinfo"].download
        self.assertEqual(download.path, "util/moni/SysInfo.lha")
        self.assertNotIn("noFPU", download.path,
                         "the no-FPU patch is a .pch for 4.0, not a program")

    def test_it_lands_somewhere_it_can_be_run_from(self):
        package = packages.CATALOGUE_BY_KEY["sysinfo"]
        self.assertTrue(package.download.stage.startswith("Utilities/"))
        self.assertNotIn("Storage/Install", package.download.stage)


class MagicWbIsGone(unittest.TestCase):
    """Unsupported, unregistrable, and its Installer broke a real machine.

    Its fonts and patterns were kept for a while with the Installer withheld;
    with the software no longer supported at all it left the catalogue.
    """

    def test_it_is_not_in_the_catalogue(self):
        self.assertNotIn("magicwb", packages.CATALOGUE_BY_KEY)

    def test_nothing_suggests_it(self):
        from pistorm_imager.core.machines import Display      # noqa: PLC0415
        for machine in machines.MACHINES:
            for display in Display:
                self.assertNotIn("magicwb",
                                 packages.suggested(machine, display))


class IgameIsInstalledStandalone(unittest.TestCase):
    """Nothing from a donor. A donor's copy is whatever its author installed
    - PiMiga's is v2.1 from 2022 - and it arrives with that person's games
    list, screenshots and settings, all written against their machine. The
    release from Aminet is the whole package and starts empty, which is what
    a program that scans your own drives should do.
    """

    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["igame"]

    def test_it_comes_from_its_own_release(self):
        self.assertIsNotNone(self.package.download)
        self.assertEqual(self.package.download.path, "util/misc/igame.lha")
        self.assertTrue(all(i.startswith("iGame-v3.0.0")
                            for i, _d in self.package.download.items))

    def test_the_processor_matched_build_is_the_one_the_icon_launches(self):
        """Emu68 gives a PiStorm a 68040, one binary per processor is
        shipped, and the icon launches whatever is called plain "iGame"."""
        renames = {name: (inside, dest)
                   for inside, dest, name in self.package.download.rename}
        self.assertIn("iGame", renames)
        inside, dest = renames["iGame"]
        self.assertTrue(inside.endswith(".040"), inside)
        self.assertEqual(dest, "Programs/iGame")

    def test_it_still_needs_mui(self):
        """Its list and its classes are MUI ones, which no download here
        supplies: NList, NListview, Guigfx and TextEditor."""
        self.assertIn("mui", self.package.requires)


class ABareDriveHasNoBootPartition(unittest.TestCase):
    """The whole file is the Amiga drive, so there is nothing to size."""

    def _config(self, **kw):
        from pistorm_imager.core import builder
        from pistorm_imager.core.util import GIB
        return builder.BuildConfig(
            target="/tmp/x.hdf", image_size=2 * GIB, boot_size=0,
            amiga_partitions=[builder.AmigaPartitionSpec(
                name="DH0", bootable=True, size=None)], **kw)

    def test_a_bare_drive_is_not_asked_for_one(self):
        problems = self._config(output_hdf=True).validate()
        self.assertFalse([p for p in problems if "boot partition must" in p])

    def test_a_card_still_is(self):
        problems = self._config(output_hdf=False).validate()
        self.assertTrue([p for p in problems if "boot partition must" in p])


class TheNewestReleaseWins(unittest.TestCase):
    """A published release is the newest there is; a donor's copy is whatever
    its author installed. The release goes on first and the donor fills in
    what the archive does not carry."""

    def test_a_truncated_download_is_not_kept(self):
        """It is still a file, and caching it means every build afterwards
        fails to unpack an archive that looks like it is already there."""
        import io
        import urllib.request
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = Path(tmp.name)
        package = packages.CATALOGUE_BY_KEY["newinstaller"]

        class Short(io.BytesIO):
            headers = {"Content-Length": "1000"}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with unittest.mock.patch.object(packages, "cache_dir", lambda: cache), \
                unittest.mock.patch.object(urllib.request, "urlopen",
                                           lambda *a, **k: Short(b"x" * 10)):
            log = _Recorder()
            self.assertIsNone(packages.download_archive(package, log))
            self.assertIn("stopped early", " ".join(log.lines))
        self.assertEqual(list(cache.glob("*.lha")), [])

    def test_newinstaller_is_offered(self):
        package = packages.CATALOGUE_BY_KEY["newinstaller"]
        self.assertIsNotNone(package.download)
        places = {dest for _src, dest in package.download.items}
        self.assertIn("C", places)
        self.assertIn("Libs", places)

    def test_newinstaller_does_not_bring_an_openurl_with_no_handler(self):
        #  Reported as iGame complaining of a missing library and asking for
        #  a reinstall: NewInstaller's drawer carries openurl.library 3.0,
        #  which loads L:OpenURL-Handler - not in the archive - and its own
        #  script copies it only when asked to.  Copying the whole drawer
        #  put it on every card, and every program that opens it stopped.
        package = packages.CATALOGUE_BY_KEY["newinstaller"]
        sources = [src for src, _dest in package.download.items]
        self.assertNotIn("NewInstaller1_7/Libs", sources,
                         "the drawer holds openurl.library as well")
        self.assertFalse([s for s in sources if "openurl" in s.lower()])
        #  The ones its script does copy are still there - reqtools by way
        #  of its own package, so a ticked ReqTools is not outranked.
        for name in ("guigfx", "render", "identify"):
            self.assertIn(f"NewInstaller1_7/Libs/{name}.library", sources)
        self.assertIn("reqtools", package.requires)
        self.assertNotIn("NewInstaller1_7/Libs/reqtools.library", sources)

    def test_where_a_download_comes_from_is_named(self):
        self.assertEqual(
            packages.CATALOGUE_BY_KEY["newinstaller"].download.where, "Aminet")


class IgameNeedsNoDonor(unittest.TestCase):
    """Everything iGame opens can be fetched, so a card built from floppies
    and Aminet alone has a working iGame. Its window is MUI, and the classes
    it uses are not part of MUI itself."""

    def test_it_declares_the_classes_it_opens(self):
        needs = set(packages.CATALOGUE_BY_KEY["igame"].requires)
        #  Not Guigfx: it and render.library are compiled for a processor
        #  with an FPU, which Emu68 does not give a PiStorm, and iGame lists
        #  them as optional.
        #  WBRun, so a game added by hand starts as its icon would start it;
        #  a system that has its own newer one keeps it.
        self.assertEqual(needs, {"mui", "mcc_nlist", "mcc_texteditor",
                                 "mcc_urltext", "wbrun"})

    def test_each_of_those_can_be_downloaded(self):
        for key in packages.CATALOGUE_BY_KEY["igame"].requires:
            package = packages.CATALOGUE_BY_KEY[key]
            self.assertIsNotNone(package.download,
                                 f"{key} has no download, so a card with no "
                                 f"donor cannot have iGame")

    def test_the_classes_land_where_mui_looks_for_them(self):
        for key in ("mcc_nlist", "mcc_texteditor", "mcc_urltext"):
            places = {dest for _src, dest
                      in packages.CATALOGUE_BY_KEY[key].download.items}
            self.assertIn("System/MUI/Libs/mui", places, key)

    def test_ticking_igame_brings_them_all(self):
        self.assertEqual(
            packages.expand(["igame"]),
            ["mui", "mcc_nlist", "mcc_texteditor", "mcc_urltext", "wbrun",
             "igame"])


class TheFpuExplanationWasWrong(unittest.TestCase):
    """iGame does not get the guigfx stack, and the reason is not the FPU.

    What is established: iGame listed games and did nothing when one was
    clicked; iGame's own site names guigfx.library and render.library; with
    them off the card and no_guigfx=1 in its preferences it works. Those
    assertions are what this class guards, and they stand.

    What was wrong was the explanation written around them - that Emu68
    gives a PiStorm a 68040 with no FPU, so an FPU instruction is a line-F
    exception. Emu68's own overlays.md lists "no_fpu - Disables the FPU
    entirely", and a switch that disables one is a switch on a machine that
    has one; this tool never writes it. The instruction counts do not rescue
    the claim either: decoding the extension word of every F-line opcode in
    both libraries, all of them are 68040 on-chip operations, with not one
    68881 transcendental that would need a trap. Why the libraries fail here
    is unestablished."""

    def test_igame_does_not_ask_for_the_guigfx_stack(self):
        needs = packages.CATALOGUE_BY_KEY["igame"].requires
        self.assertNotIn("mcc_guigfx", needs)

    def test_the_guigfx_class_is_not_offered_at_all(self):
        """guigfx.library opens render.library, render.library carries 153
        floating point instructions, and no build without them exists."""
        self.assertNotIn("mcc_guigfx", packages.CATALOGUE_BY_KEY)

    def test_igame_is_told_not_to_look_for_it(self):
        written = {item.name: item.text for item
                   in packages.CATALOGUE_BY_KEY["igame"].download.write}
        self.assertIn("igame.prefs", written)
        self.assertIn("no_guigfx=1", written["igame.prefs"])


class FilesThisToolWritesItself(unittest.TestCase):
    """Not only for an archive laid out drawer by drawer: a settings file
    saying which of a program's optional pieces this machine can use belongs
    to any download. It was only produced on the merge path, so iGame's
    preferences were silently never written."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_plain_download_writes_them_too(self):
        package = packages.CATALOGUE_BY_KEY["igame"]
        self.assertFalse(package.download.merge, "iGame is not a merge")
        pairs = packages._written(package, _Recorder())
        names = {Path(source).name for source, _dest in pairs}
        self.assertIn("igame.prefs", names)

    def test_the_prefs_say_what_the_machine_cannot_do(self):
        pairs = packages._written(packages.CATALOGUE_BY_KEY["igame"],
                                  _Recorder())
        text = Path(pairs[0][0]).read_text()
        self.assertIn("no_guigfx=1", text)


class ABootScriptIsNotAnOperatingSystem(unittest.TestCase):
    """ClassicWB's drive has a Startup-Sequence and it is an installer: on
    the first boot it asks for a Workbench floppy and copies the copyright
    files off it, because Workbench is still sold. Reading that as a complete
    system offered a card that boots into an installer wanting a floppy
    drive."""

    def _system(self, **found):
        from pistorm_imager.core import presets
        return presets.ImageSystem(label="test", found=found)

    def test_a_boot_script_without_loadwb_still_needs_floppies(self):
        system = self._system(bootable=True, workbench=False, whdload=True)
        self.assertTrue(system.needs_floppies)
        self.assertIn("no C:LoadWB", system.describe())

    def test_a_real_system_does_not(self):
        system = self._system(bootable=True, workbench=True)
        self.assertFalse(system.needs_floppies)
        self.assertIn("complete system", system.describe())

    def test_no_boot_script_at_all_still_needs_them(self):
        self.assertTrue(self._system(bootable=False).needs_floppies)


class DrawersAreVisibleWithoutADonor(unittest.TestCase):
    """A card can be built from floppies and Aminet alone. Nothing then had a
    drawer icon to copy, so Programs - which is where every package goes -
    was created without one and did not appear on Workbench at all. iGame was
    on the card and could not be found."""

    def test_a_real_drawer_icon_comes_out_of_the_floppies(self):
        folder = Path(__file__).resolve().parent.parent / "samples" / "workbench"
        if not list(folder.glob("*.adf")):
            self.skipTest("no ADFs in samples")
        into = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, into, ignore_errors=True)
        from pistorm_imager.core import amigaos, amigainfo
        made = amigaos.drawer_icon_from_disks(folder, into)
        self.assertIsNotNone(made, "no drawer icon found on any Workbench disk")
        self.assertTrue(amigainfo.is_drawer_icon(made.read_bytes()),
                        "what was taken is not a drawer icon")

    def test_nothing_is_taken_from_a_folder_with_no_disks(self):
        from pistorm_imager.core import amigaos
        into = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, into, ignore_errors=True)
        self.assertIsNone(amigaos.drawer_icon_from_disks(into, into))


class ACardThatCannotBootIsRefused(unittest.TestCase):
    """ClassicWB's drive boots and carries no Workbench: no C:LoadWB, no
    C:IPrefs, no Version, because those are Commodore's. Built without the
    disks it stops at a Shell saying "C:Version: Unknown command" - and
    taking its own installer away, which is what finishing the install does,
    makes that worse rather than better."""

    def _config(self, hdf, **kw):
        from pistorm_imager.core import builder
        return builder.BuildConfig(
            target="/tmp/card.img",
            amiga_partitions=[builder.AmigaPartitionSpec(
                "DH0", None, "PFS3", True, 0, content_hdf=str(hdf))], **kw)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_drive_with_no_workbench_and_no_disks_is_refused(self):
        from pistorm_imager.core import builder, presets
        with unittest.mock.patch.object(
                presets, "inspect_image_system",
                lambda *a, **k: presets.ImageSystem(found={"bootable": True})):
            with self.assertRaises(RuntimeError) as caught:
                builder._check_the_system_can_boot(
                    self._config("/somewhere/System.hdf"), None)
        self.assertIn("cannot boot", str(caught.exception))

    def test_with_the_disks_it_is_allowed(self):
        from pistorm_imager.core import builder, presets
        with unittest.mock.patch.object(
                presets, "inspect_image_system",
                lambda *a, **k: presets.ImageSystem(found={"bootable": True})):
            builder._check_the_system_can_boot(
                self._config("/somewhere/System.hdf", install_amigaos=True,
                             adf_folder="/disks"), None)

    def test_a_drive_that_brings_its_own_is_fine(self):
        from pistorm_imager.core import builder, presets
        with unittest.mock.patch.object(
                presets, "inspect_image_system",
                lambda *a, **k: presets.ImageSystem(
                    found={"bootable": True, "workbench": True})):
            builder._check_the_system_can_boot(
                self._config("/somewhere/System.hdf"), None)


class ChoicesThatBuildAndMislead(unittest.TestCase):
    """Distinct from what is refused: combinations that produce a working
    card doing something other than the settings suggest. They are said
    before anything is written, and the build goes ahead."""

    def _config(self, **kw):
        from pistorm_imager.core import builder
        parts = kw.pop("partitions", None) or [
            builder.AmigaPartitionSpec("DH0", 1024 ** 3, "PFS3", True, 0)]
        return builder.BuildConfig(target="/tmp/card.img",
                                   amiga_partitions=parts, **kw)

    def _games_drive(self):
        from pistorm_imager.core import builder
        return [builder.AmigaPartitionSpec("DH0", 1024 ** 3, "PFS3", True, 0),
                builder.AmigaPartitionSpec("DH1", None, "PFS3", False, -128,
                                           volume_name="Games",
                                           content_folder="/x/Games")]

    def test_games_with_nothing_to_launch_them(self):
        said = self._config(partitions=self._games_drive()).concerns()
        self.assertTrue([s for s in said if "WHDLoad is not installed" in s])

    def test_and_not_when_whdload_is_there(self):
        said = self._config(partitions=self._games_drive(),
                            package_keys=["whdload"]).concerns()
        self.assertFalse([s for s in said if "WHDLoad is not installed" in s])

    def test_igame_with_no_games(self):
        said = self._config(package_keys=["igame", "whdload"]).concerns()
        self.assertTrue([s for s in said if "empty list" in s])

    def test_workbench_on_a_screen_the_card_has_not_got(self):
        said = self._config(workbench_on_rtg=True, rtg_display=False).concerns()
        self.assertTrue([s for s in said if "no RTG display" in s])

    def test_an_rtg_card_with_no_rtg_driver(self):
        said = self._config(rtg_display=True).concerns()
        self.assertTrue([s for s in said if "no RTG screen to open on" in s])

    def test_an_ide_drive_behind_a_pistorm_names_the_pistorms_own_card(self):
        #  The drive carries Picasso96; the Pi's HDMI mode and video memory
        #  are in config.txt on the PiStorm's card, which this does not write.
        said = self._config(amiga_only=True, install_emu68=False,
                            rtg_display=True,
                            package_keys=["picasso96"]).concerns()
        self.assertTrue([s for s in said if "PiStorm's own card" in s])
        said = self._config(amiga_only=True, install_emu68=False,
                            rtg_display=True, accelerator="accelerator",
                            accelerator_cpu="68030",
                            package_keys=["picasso96"]).concerns()
        self.assertFalse([s for s in said if "PiStorm's own card" in s])

    def test_rtg_without_a_pistorm_is_allowed_and_names_the_board(self):
        #  The drive may go into a machine with an RTG card of its own, so it
        #  is not refused - but Picasso96 is set up for Emu68's board.
        config = self._config(amiga_only=True, install_emu68=False,
                              rtg_display=True, accelerator="stock",
                              package_keys=["picasso96"])
        self.assertFalse([p for p in config.validate() if "RTG" in p])
        said = config.concerns()
        self.assertTrue([s for s in said if "VideoCore as its board" in s])
        said = self._config(rtg_display=True,
                            package_keys=["picasso96"]).concerns()
        self.assertFalse([s for s in said if "VideoCore as its board" in s])

    def test_software_nobody_can_fetch_on_your_behalf(self):
        #  Roadshow's publisher serves the archive only to a browser, so the
        #  card is built without it unless a copy is already cached.  The
        #  cache is pointed somewhere empty here: asking the real one made
        #  this test say different things on different machines, and it
        #  passed only because the warning did not look in the cache either.
        from pistorm_imager.core import packages as pk       # noqa: PLC0415
        empty = Path(tempfile.mkdtemp(prefix="pistorm-nocache-"))
        self.addCleanup(shutil.rmtree, empty, True)
        with unittest.mock.patch.object(pk, "cache_dir", lambda: empty):
            said = self._config(package_keys=["roadshow"]).concerns()
        label = pk.CATALOGUE_BY_KEY["roadshow"].label
        self.assertTrue([s for s in said if label in s], said)

    def test_a_card_with_nothing_on_its_drives(self):
        said = self._config().concerns()
        self.assertTrue([s for s in said if "Nothing is being put" in s])

    #  ------------------------------------------------------------------
    #  Two packages doing one job.
    #
    #  The window asks about this the moment somebody switches a second one
    #  on, and settles the rows silently when they arrive from a saved job,
    #  the suggested set or the display forcing a package on.  So a saved
    #  configuration holding NewIcons beside DefIcons44 built a card with two
    #  default icon systems and warned nowhere.  The pair is discovered from
    #  the catalogue's own ``role`` fields rather than named here, so this
    #  keeps testing the rule and not one example of it.

    def _a_shared_role(self):
        from pistorm_imager.core import packages as pk       # noqa: PLC0415
        by_role: dict[str, list] = {}
        for package in pk.CATALOGUE:
            if package.role:
                by_role.setdefault(package.role, []).append(package)
        for role, rivals in sorted(by_role.items()):
            if len(rivals) > 1 and role not in pk.EXCLUSIVE_ROLES:
                return role, rivals
        self.skipTest("no two packages share a role")
        raise AssertionError                        # unreachable

    def test_two_packages_doing_one_job_are_said(self):
        role, rivals = self._a_shared_role()
        said = self._config(
            package_keys=[p.key for p in rivals]).concerns()
        clash = [s for s in said if f"both a {role} system" in s]
        self.assertTrue(clash, said)
        #  Both are named, so the person can tell which to drop.
        for package in rivals:
            self.assertIn(package.label, clash[0])

    def test_one_of_them_on_its_own_is_not(self):
        role, rivals = self._a_shared_role()
        said = self._config(package_keys=[rivals[0].key]).concerns()
        #  The clash itself, not any mention of the role: a clean machine
        #  is also told that Roadshow, a TCP/IP stack, cannot be fetched.
        self.assertFalse([s for s in said if f"both a {role} system" in s],
                         said)

    def test_it_is_not_left_to_the_window_to_notice(self):
        """The defect this guards: the check living only in the GUI.

        The dialog is skipped whenever rows are settled rather than clicked,
        which is every restored job, so a build path with no window at all -
        the command line - had nothing to say either.
        """
        role, rivals = self._a_shared_role()
        said = self._config(package_keys=[p.key for p in rivals]).concerns()
        self.assertTrue([s for s in said if "two of them" in s], said)


class TheCardSaysWhatWasPutOnIt(unittest.TestCase):
    """AmigaOS has no uninstaller, so the card carries its own record.

    Commodore's Installer never had a removal facility, and nothing this
    imager installs goes through Installer at all - the files are copied into
    place directly - so there is no install log for any of the Aminet
    uninstallers to work from. Taking a package off a finished card meant
    reading an hour-old build log, if it was still on the screen. The card now
    says so itself, in S:PiStorm-Installed.
    """

    def setUp(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        self.builder = builder
        self.folder = Path(tempfile.mkdtemp(prefix="pistorm-manifest-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def _package_with_its_own_drawer(self) -> str:
        drawer = self.folder / "PowerWindows"
        (drawer / "Docs").mkdir(parents=True)
        (drawer / "PowerWindows").write_bytes(b"prog")
        (drawer / "Docs" / "PowerWindows.guide").write_bytes(b"doc")
        return str(drawer)

    def _package_merged_into_the_system(self) -> str:
        commands = self.folder / "whdload-c"
        commands.mkdir()
        (commands / "WHDLoad").write_bytes(b"prog")
        (commands / "WHDLoadCD32").write_bytes(b"prog")
        return str(commands)

    def test_a_packages_own_drawer_is_named_as_a_drawer(self):
        pairs = [(self._package_with_its_own_drawer(),
                  "Utilities/PowerWindows")]
        landed = {pairs[0]: (["Utilities/PowerWindows/PowerWindows",
                              "Utilities/PowerWindows/Docs/PowerWindows.guide"],
                             True)}
        entries = self.builder._manifest_entries(pairs,
                                                 {pairs[0]: "powerwindows"},
                                                 landed)
        self.assertEqual([label for label, _ in entries], ["PowerWindows"],
                         "the package's own name is what a reader can act on, "
                         "not the key this code happens to file it under")
        listed = entries[0][1]
        self.assertEqual(len(listed), 1,
                         "a package's own drawer is one line, not a file list")
        self.assertTrue(listed[0].startswith("Utilities/PowerWindows"),
                        listed[0])
        self.assertIn("2 files", listed[0],
                      "the count is what says whether it is worth deleting")

    def test_files_merged_into_a_system_drawer_are_listed_one_by_one(self):
        #  The dangerous case. WHDLoad puts its commands into C, which
        #  AmigaDOS owns: naming the drawer would read as "Delete SYS:C ALL"
        #  and take the operating system with it.
        pairs = [(self._package_merged_into_the_system(), "C")]
        entries = self.builder._manifest_entries(pairs, {pairs[0]: "whdload"})
        listed = entries[0][1]
        self.assertIn("C/WHDLoad", listed)
        self.assertIn("C/WHDLoadCD32", listed)
        self.assertNotIn("C", listed, "the whole C: drawer must never be named")
        for line in listed:
            self.assertNotIn("whole drawer", line, line)

    def test_the_startup_lines_are_recorded_too(self):
        config = self.builder.BuildConfig(target="/tmp/x",
                                          package_keys=["fblit"])
        pairs = [(self._package_with_its_own_drawer(),
                  "Utilities/PowerWindows")]
        text = self.builder._manifest_text(
            config, pairs, {pairs[0]: "powerwindows"},
            {pairs[0]: (["Utilities/PowerWindows/PowerWindows"], True)})
        self.assertIn("User-Startup", text,
                      "a line left behind in User-Startup runs a program that "
                      "is no longer there")
        self.assertIn("C:FBlit", text)

    def test_nothing_installed_means_no_file_at_all(self):
        config = self.builder.BuildConfig(target="/tmp/x")
        self.assertEqual(self.builder._manifest_text(config, [], {}), "")

    def test_it_really_lands_on_the_drive(self):
        #  Not the pure function alone: the last time a helper was tested
        #  without its caller, the caller was missing an import and every
        #  build died on it while the tests stayed green.
        from pistorm_imager.core import amigaos, pfs3, rdb      # noqa: PLC0415
        image = self.folder / "drive.hdf"
        size = 8 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        pairs = [(self._package_merged_into_the_system(), "C")]
        config = self.builder.BuildConfig(target="/tmp/x",
                                          package_keys=["whdload"])
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            self.builder._write_manifest(volume, config, pairs,
                                         {pairs[0]: "whdload"}, Progress())
            volume.close()
        with open(image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            entry = back.find(self.builder.MANIFEST_PATH)
            self.assertIsNotNone(entry, "no record was written to the card")
            text = back.read_file(entry).decode("latin-1")
        self.assertIn("C/WHDLoad", text)
        self.assertIn("Delete SYS:", text, "it has to say how to use it")

    def test_an_imported_drives_old_record_is_not_left_standing(self):
        #  A card built from a drive that this imager built before brings the
        #  earlier build's manifest with it. Read afterwards it would describe
        #  software that is not there and miss software that is.
        fixer = compat.Compatibility(Progress())
        fixer.displace([self.builder.MANIFEST_PATH])
        fixer.offer(self.builder.MANIFEST_PATH, b"; an older card")
        self.assertTrue(fixer.skip(self.builder.MANIFEST_PATH),
                        "the old record must be held back so ours can land")

    def test_a_real_build_writes_it(self):
        #  The whole path, not the writer alone: a helper can be correct and
        #  never called, which is how a missing import once broke every build
        #  with the tests still green.
        from pistorm_imager.core import mbr, pfs3               # noqa: PLC0415
        drive = self.folder / "drive"
        (drive / "S").mkdir(parents=True)
        (drive / "S" / "Startup-Sequence").write_bytes(b"Echo hello\n")
        #  The drive brings a library of its own, and an overlay offers the
        #  same one. It is not written, so it is not this build's to claim.
        (drive / "Libs").mkdir()
        (drive / "Libs" / "guigfx.library").write_bytes(b"the drive's own")
        overlay = self.folder / "PowerWindows"
        overlay.mkdir()
        (overlay / "PowerWindows").write_bytes(b"prog")
        offered = self.folder / "libs-overlay"
        offered.mkdir()
        (offered / "guigfx.library").write_bytes(b"ours")
        (offered / "identify.library").write_bytes(b"ours")

        image = self.folder / "out.hdf"
        size = 200 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        config = self.builder.BuildConfig(
            target=str(image), install_amigaos=False,
            amiga_partitions=[self.builder.AmigaPartitionSpec(
                name="DH0", size=180 * 1024 * 1024, bootable=True,
                volume_name="System", content_folder=str(drive),
                overlays=[(str(overlay), "Utilities/PowerWindows"),
                          (str(offered), "Libs")])])
        progress = Progress()
        with open(image, "r+b") as handle:
            table = self.builder._build_rdb(config, size // 512, progress)
            table.write(handle, 0)
            whole = mbr.MbrPartition(0, 0, mbr.TYPE_AMIGA, 0, size // 512)
            self.builder._install_content(config, handle, whole, table,
                                          progress)
        with open(image, "rb") as handle:
            offset = table.partitions[0].byte_offset(table.geometry, 0)
            volume = pfs3.Pfs3Volume(handle, offset)
            entry = volume.find(self.builder.MANIFEST_PATH)
            self.assertIsNotNone(entry,
                                 "a finished drive carries no record of what "
                                 "this build put on it")
            text = volume.read_file(entry).decode("latin-1")
        self.assertIn("Utilities/PowerWindows", text)
        self.assertIn("whole drawer, 1 file", text)
        self.assertIn("Libs/identify.library", text,
                      "the library this build really wrote is missing")
        self.assertNotIn("guigfx", text,
                         "the drive's own library was skipped as already "
                         "present, so claiming it is an instruction to delete "
                         "somebody else's file")

    def test_a_name_that_is_not_utf8_does_not_end_the_build(self):
        #  MUI ships Locale/Catalogs/francais with a latin-1 cedilla, which
        #  arrives from the host as a lone surrogate. A plain latin-1 encode
        #  raises on it, and this file is written at the very last step of a
        #  build that takes an hour: it took the whole card with it, unclosed
        #  and unformatted, after every file had already been copied.
        from pistorm_imager.core import amigaos, pfs3, rdb      # noqa: PLC0415
        merged = self.folder / "catalogs"
        (merged / "fran\udce7ais").mkdir(parents=True)
        (merged / "fran\udce7ais" / "mui.catalog").write_bytes(b"cat")
        pairs = [(str(merged), "Locale/Catalogs")]
        config = self.builder.BuildConfig(target="/tmp/x")

        text = self.builder._manifest_text(config, pairs, {})
        self.assertIn("Locale/Catalogs/fran\udce7ais/mui.catalog", text)
        #  Written back as the byte the Amiga had in the first place.
        self.assertIn(b"fran\xe7ais", self.builder._amiga_bytes(text))

        image = self.folder / "cat.hdf"
        size = 8 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            self.builder._write_manifest(volume, config, pairs, {}, Progress())
            volume.close()
        with open(image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            self.assertIsNotNone(back.find(self.builder.MANIFEST_PATH))

    def test_nothing_it_can_do_ends_a_build(self):
        #  Whatever else goes wrong in here, an hour of copying is not thrown
        #  away for a file that is only a convenience.
        class Broken:
            def makedirs(self, _where):
                raise RuntimeError("the drive said no")

        progress = Progress()
        said = []
        progress.log = said.append
        config = self.builder.BuildConfig(target="/tmp/x")
        pairs = [(self._package_with_its_own_drawer(),
                  "Utilities/PowerWindows")]
        self.builder._write_manifest(Broken(), config, pairs,
                                     {pairs[0]: "powerwindows"}, progress)
        self.assertTrue(any("WARNING" in line and "card is unaffected" in line
                            for line in said),
                        f"the failure has to be reported, not swallowed: {said}")

    def test_a_drawer_the_system_owns_is_never_named_however_it_arrived(self):
        #  The near-miss. Every package that merges into a system drawer does
        #  so under exactly that drawer's own name - the build log shows
        #  "Libs/ -> Libs", "C/ -> C" and "S/ -> S" - so deciding by whether
        #  the source drawer's name matched the destination would have written
        #  "C ; whole drawer" into a file whose header says to delete what it
        #  lists. That is "Delete SYS:C ALL", and the end of AmigaDOS.
        for name in ("C", "Libs", "S", "L", "Devs", "WBStartup", "Prefs"):
            with self.subTest(drawer=name):
                source = self.folder / "same" / name
                source.mkdir(parents=True, exist_ok=True)
                (source / "thing").write_bytes(b"x")
                pairs = [(str(source), name)]
                listed = self.builder._manifest_entries(pairs, {})[0][1]
                self.assertEqual(listed, [f"{name}/thing"],
                                 f"{name} must be listed file by file")
                for line in listed:
                    self.assertNotIn("whole drawer", line, line)

    def test_a_drawer_the_package_brought_is_named_even_if_renamed(self):
        #  WookieChat unpacks as "WookieChat2.11_OS3_Installer" and lands in
        #  Internet/WookieChat. Matching on the source name listed all 145 of
        #  its files; the destination is the package's own drawer, so one line
        #  says it.
        source = self.folder / "WookieChat2.11_OS3_Installer"
        (source / "Docs").mkdir(parents=True)
        (source / "WookieChat").write_bytes(b"x")
        (source / "Docs" / "readme").write_bytes(b"x")
        pairs = [(str(source), "Internet/WookieChat")]
        landed = {pairs[0]: (["Internet/WookieChat/WookieChat",
                              "Internet/WookieChat/Docs/readme"], True)}
        listed = self.builder._manifest_entries(pairs, {}, landed)[0][1]
        self.assertEqual(len(listed), 1, listed)
        self.assertIn("Internet/WookieChat  ; whole drawer, 2 files", listed[0])

    def test_the_drawers_this_build_shares_out_are_not_named_either(self):
        #  Several packages land side by side in Internet, Audio and Programs.
        #  Naming one of those as a package's own drawer would take the others
        #  with it.
        for name in ("Internet", "Audio", "Programs", "Storage/Install"):
            with self.subTest(drawer=name):
                source = self.folder / "shared" / name.replace("/", "-")
                source.mkdir(parents=True, exist_ok=True)
                (source / "thing").write_bytes(b"x")
                pairs = [(str(source), name)]
                listed = self.builder._manifest_entries(pairs, {})[0][1]
                self.assertEqual(listed, [f"{name}/thing"])

    def test_only_what_was_really_written_is_claimed(self):
        #  Read off a finished card. NewInstaller's overlay offers five
        #  libraries the drive already had - the log says "skipped
        #  guigfx.library: already exists" - and the record claimed all five
        #  as its own. Following it would have deleted ClassicWB's copies
        #  under NewInstaller's name.
        source = self.folder / "newinstaller"
        source.mkdir()
        for name in ("NewInstaller", "guigfx.library", "render.library"):
            (source / name).write_bytes(b"x")
        pairs = [(str(source), "Libs")]
        #  Only the first was actually written; the drive already had the
        #  other two.
        landed = {pairs[0]: (["Libs/NewInstaller"], False)}
        listed = self.builder._manifest_entries(pairs, {}, landed)[0][1]
        self.assertEqual(listed, ["Libs/NewInstaller"])
        self.assertNotIn("Libs/guigfx.library", listed,
                         "a file this build did not write must never be "
                         "offered up for deletion")

    def test_a_drawer_the_drive_already_had_is_not_claimed_whole(self):
        #  ClassicWB brings its own System/MUI. Our MUI merges 56 files into
        #  it and skips 339, so naming the drawer would hand over the drive's
        #  MUI as though this build had put it there.
        source = self.folder / "MUI"
        source.mkdir()
        (source / "muimaster.library").write_bytes(b"x")
        pairs = [(str(source), "System/MUI")]
        landed = {pairs[0]: (["System/MUI/muimaster.library"], False)}
        listed = self.builder._manifest_entries(pairs, {}, landed)[0][1]
        self.assertEqual(listed, ["System/MUI/muimaster.library"])
        for line in listed:
            self.assertNotIn("whole drawer", line, line)

    def test_the_copy_reports_only_the_files_it_wrote(self):
        #  The plumbing this rests on: install_tree's report must exclude a
        #  file the volume already had.
        from pistorm_imager.core import amigaos, rdb                # noqa: PLC0415
        source = self.folder / "overlay"
        source.mkdir()
        (source / "new").write_bytes(b"new")
        (source / "old").write_bytes(b"ours")
        image = self.folder / "landings.hdf"
        size = 8 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            drawer = volume.makedirs("Libs")
            volume.write_file(drawer, "old", b"the drive's own",
                              check_existing=False)
            written = []
            amigaos.install_tree(volume, source, "Libs", Progress(),
                                 merge=True, written=written)
            volume.close()
        self.assertEqual(written, ["Libs/new"],
                         "the file the drive already had was not written by "
                         f"this build and must not be reported: {written}")


class TheCardSizeSurvivesBeingShown(unittest.TestCase):
    """An image built to a card's size has to actually fit that card.

    A 64 GB card holding 63,864,569,856 bytes was written into the size box
    as "59.48 GiB" - human_size rounds to two decimals of a GiB, which is
    steps of 10.7 MB - and building an image file reads that box back. It
    came back as 63,866,163,691: an image 1.6 MB too big for the card it was
    measured from. Found by writing it.
    """

    #  Real capacities, all multiples of the sector size.
    CARDS = (63864569856, 31914983424, 127865454592, 15931539456,
             255013289984)

    def test_a_cards_size_reads_back_as_the_same_number(self):
        from pistorm_imager.core.util import exact_size_text     # noqa: PLC0415
        from pistorm_imager.ui.window import parse_size          # noqa: PLC0415
        for size in self.CARDS:
            with self.subTest(card=size):
                self.assertEqual(parse_size(exact_size_text(size)), size)

    def test_the_rounded_text_is_the_one_that_does_not(self):
        #  The guard is only worth anything if it fails for the old text.
        #  Rounding to two decimals of a GiB misses in both directions: a
        #  card that reads back smaller quietly wastes up to 10 MB, and one
        #  that reads back larger will not take the image at all. Every one
        #  of these five real capacities is wrong one way or the other.
        from pistorm_imager.core.util import human_size          # noqa: PLC0415
        from pistorm_imager.ui.window import parse_size          # noqa: PLC0415
        wrong = {size: parse_size(human_size(size)) for size in self.CARDS
                 if parse_size(human_size(size)) != size}
        self.assertEqual(len(wrong), len(self.CARDS),
                         "human_size is lossy for every real card capacity")
        too_big = [size for size, back in wrong.items() if back > size]
        self.assertTrue(too_big, "the case that costs a write: an image "
                                 "larger than the card it was measured from")

    def test_an_image_measured_from_a_card_is_never_bigger_than_it(self):
        from pistorm_imager.core.util import exact_size_text     # noqa: PLC0415
        from pistorm_imager.ui.window import parse_size          # noqa: PLC0415
        for size in self.CARDS:
            with self.subTest(card=size):
                self.assertLessEqual(parse_size(exact_size_text(size)), size,
                                     "an image larger than the card it was "
                                     "measured from cannot be written to it")


class AnythingInWBStartupHasToActuallyStart(unittest.TestCase):
    """Workbench runs the icons in WBStartup, not the files.

    Two opposite failures, both found by reading a finished card:

    A program with **no icon** is never started at all. DefIcons, FullPalette
    and MagicMenu were each copied into WBStartup without theirs, so every
    card this tool has built carried three programs that could not run - the
    missing colour icons being the visible half of it.

    A program **with** an icon and no DONOTWAIT stops the boot, because
    Workbench waits for it to exit and a commodity never does. FullPalette's
    own icon, as shipped, has no DONOTWAIT: supplying the icons without also
    checking for it would have turned three inert programs into a card that
    does not finish booting.
    """

    def _wbstartup_items(self):
        from pistorm_imager.core import packages                # noqa: PLC0415
        for package in packages.CATALOGUE:
            download = getattr(package, "download", None)
            if download is None:
                continue
            landings = [(inside, dest) for inside, dest in download.items]
            landings += [(inside, dest) for inside, dest, _new
                         in download.rename]
            for inside, dest in landings:
                if str(dest).strip("/").lower() == "wbstartup":
                    yield package, inside, dest

    def test_every_program_put_in_wbstartup_brings_its_icon(self):
        from pistorm_imager.core import packages                # noqa: PLC0415
        for package in packages.CATALOGUE:
            download = getattr(package, "download", None)
            if download is None:
                continue
            #  The name each item lands under, which for a rename is the new
            #  one - that is what Workbench matches an icon against.
            landed = [Path(inside).name for inside, dest in download.items
                      if str(dest).strip("/").lower() == "wbstartup"]
            landed += [new for _inside, dest, new in download.rename
                       if str(dest).strip("/").lower() == "wbstartup"]
            programs = [n for n in landed if not n.lower().endswith(".info")]
            icons = {n.lower() for n in landed if n.lower().endswith(".info")}
            for program in programs:
                with self.subTest(package=package.key, program=program):
                    self.assertIn(f"{program.lower()}.info", icons,
                                  f"{package.label} puts {program} in "
                                  f"WBStartup with no icon, so Workbench "
                                  f"will never start it")

    def test_an_icon_without_donotwait_is_given_one(self):
        from pistorm_imager.core import amigainfo, compat        # noqa: PLC0415
        plain = amigainfo.write_tooltypes(_an_icon(), ["CX_PRIORITY=0"])
        self.assertNotIn("DONOTWAIT", amigainfo.read_tooltypes(plain))
        fixer = compat.Compatibility(Progress())
        fixed = fixer.offer("WBStartup/FullPalette.info", plain)
        self.assertIn("DONOTWAIT", amigainfo.read_tooltypes(fixed))
        self.assertIn("CX_PRIORITY=0", amigainfo.read_tooltypes(fixed),
                      "the icon's own tool types must survive")

    def test_an_icon_that_has_it_is_left_exactly_alone(self):
        from pistorm_imager.core import amigainfo, compat        # noqa: PLC0415
        already = amigainfo.write_tooltypes(_an_icon(), ["DONOTWAIT"])
        fixer = compat.Compatibility(Progress())
        self.assertEqual(fixer.offer("WBStartup/FreeWheel.info", already),
                         already)

    def test_only_wbstartup_is_touched(self):
        #  ClickToFront's icon has no DONOTWAIT and does not need one: it
        #  lives in Utilities, where nothing starts it.
        from pistorm_imager.core import amigainfo, compat        # noqa: PLC0415
        plain = amigainfo.write_tooltypes(_an_icon(), [])
        fixer = compat.Compatibility(Progress())
        self.assertEqual(
            fixer.offer("Utilities/ClickToFront/ClickToFront.info", plain),
            plain)

    def test_something_that_is_not_an_icon_is_not_mangled(self):
        #  MagicMenu ships an "icon" that is a PNG file with an .info name.
        #  Workbench 3.1 cannot read it, and neither can this - but it must
        #  come through untouched rather than half-rewritten.
        from pistorm_imager.core import compat                   # noqa: PLC0415
        png = b"\x89PNG\r\n\x1a\n" + b"\0" * 200
        fixer = compat.Compatibility(Progress())
        self.assertEqual(fixer.offer("WBStartup/MagicMenu.info", png), png)

    def test_each_icon_named_is_one_workbench_can_read(self):
        #  MagicMenu ships two icon sets, and the obvious pick was wrong:
        #  Icons/DualPNG/MagicMenu.info is a PNG file with an .info name, an
        #  OS4 icon that Workbench 3.1 does not read. Supplying it would have
        #  left MagicMenu exactly as unstarted as no icon at all, and the
        #  catalogue cannot tell the difference by name.
        from pistorm_imager.core import amigainfo, packages      # noqa: PLC0415
        cache = packages.cache_dir()
        checked = 0
        for package, inside, _dest in self._wbstartup_items():
            if not inside.lower().endswith(".info"):
                continue
            archive = getattr(package.download, "url", "") or ""
            stem = Path(archive).name
            for suffix in (".lha", ".zip", ".run"):
                stem = stem.removesuffix(suffix)
            path = cache / f"{stem}.unpacked" / inside
            if not path.exists():
                continue                     # not fetched on this machine
            checked += 1
            with self.subTest(package=package.key, icon=inside):
                try:
                    amigainfo.read_tooltypes(path.read_bytes())
                except amigainfo.InfoError as error:
                    self.fail(f"{package.label} names {inside}, which is not "
                              f"an icon Workbench 3.1 can read ({error})")
        if not checked:
            self.skipTest("no package archives are unpacked on this machine")

    def test_the_installer_that_asks_is_not_started_at_boot(self):
        #  ClickToFront's archive holds Bryce Nesbitt's 1987 original, whose
        #  only mode is a requester offering Install or Cancel. In WBStartup
        #  it asked on every single boot.
        from pistorm_imager.core import packages                 # noqa: PLC0415
        where = {dest for _inside, dest
                 in packages.CATALOGUE_BY_KEY["clicktofront"].download.items}
        self.assertNotIn("WBStartup", where)
        for dest in where:
            self.assertTrue(dest.startswith("Utilities/"), dest)


def _an_icon() -> bytes:
    """The smallest DiskObject this project's icon reader accepts."""
    import struct                                                # noqa: PLC0415
    from pistorm_imager.core import amigainfo                    # noqa: PLC0415
    data = bytearray(78)
    struct.pack_into(">H", data, 0, 0xE310)      # ic_Magic
    struct.pack_into(">H", data, 2, 1)           # ic_Version
    data[48] = 3                                 # do_Type: a tool
    struct.pack_into(">I", data, 54, 1)          # do_ToolTypes, non-zero
    data += struct.pack(">I", 4)                 # an empty tool type array
    amigainfo.read_tooltypes(bytes(data))        # it has to parse
    return bytes(data)



class NewDrawersLookLikeTheDesktopTheyJoin(unittest.TestCase):
    """A drive being imported brings a desktop that somebody designed.

    ClassicWB's drawers are MagicWB-styled. The drawers this tool adds beside
    them - Internet/NetSurf, Utilities/SysInfo - were given a stock Workbench
    3.1 drawer icon, because the only icons on offer came off the floppies, so
    the software the user chose was the part of the desktop that looked
    foreign. Reported after a card was written.
    """

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="pistorm-drawericon-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    @staticmethod
    def _icon(kind: int) -> bytes:
        """A DiskObject the icon reader accepts, drawer or tool."""
        import struct                                            # noqa: PLC0415
        from pistorm_imager.core import amigainfo                # noqa: PLC0415
        data = bytearray(amigainfo.DISKOBJECT_SIZE)
        struct.pack_into(">H", data, 0, amigainfo.MAGIC)
        struct.pack_into(">H", data, 2, 1)
        data[amigainfo.TYPE_OFFSET] = kind
        if kind == amigainfo.WBDRAWER:
            #  A drawer icon has to carry DrawerData, or it cannot open a
            #  window and is no use to a drawer.
            struct.pack_into(">I", data, amigainfo.DRAWER_DATA, 1)
        return bytes(data) + struct.pack(">I", 4)

    def _reader(self, entries):
        icon = self._icon
        class Entry:
            def __init__(self, name): self.name = name
        class Reader:
            def listdir(self, *_a): return [Entry(n) for n in entries]
            def read_file(self, entry): return entries[entry.name]
        return Reader()

    def test_the_drives_own_drawer_icons_are_taken(self):
        from pistorm_imager.core import amigaos                  # noqa: PLC0415
        entries = {
            "Utilities": b"", "Utilities.info": self._icon(2),
            "Internet": b"", "Internet.info": self._icon(2),
            #  A tool icon is not a drawer icon: opening a drawer with one
            #  gave "unable to open script" the last time it was tried.
            "Shell": b"", "Shell.info": self._icon(3),
            #  An icon whose drawer is not there belongs to something else.
            "Gone.info": self._icon(2),
        }
        into = self.folder / "borrowed"
        found = amigaos.drawer_icons_from_volume(self._reader(entries), into)
        self.assertEqual(found, 2)
        self.assertEqual(sorted(p.name for p in into.iterdir()),
                         ["Internet.info", "Utilities.info"])

    def test_the_drive_is_preferred_over_the_floppies(self):
        #  Both offer a "utilities" drawer icon. The one already on the
        #  desktop has to win, or the new drawers stay the odd ones out.
        from pistorm_imager.core import amigaos                  # noqa: PLC0415
        drive = self.folder / "drive"
        floppy = self.folder / "floppy"
        drive.mkdir(); floppy.mkdir()
        mine, theirs = self._icon(2), self._icon(2) + b"\0" * 8
        (drive / "Utilities.info").write_bytes(mine)
        (floppy / "Utilities.info").write_bytes(theirs)
        found = amigaos._drawer_icon_sources([drive, floppy])
        self.assertEqual(found["utilities"], mine,
                         "the floppies' icon overwrote the drive's own")

    def test_the_generic_icon_comes_from_the_drive_too(self):
        #  The whole point, and it did not work: the drive's icons were
        #  harvested and merged, but the stand-in for a drawer whose name
        #  matched nothing was chosen by name across all sources - and the
        #  Workbench floppies contribute one called literally "drawer",
        #  which beat every name after it. So a MagicWB desktop still got
        #  plain 3.1 drawers for exactly the software the user chose. Found
        #  by building a card and comparing the icons byte for byte.
        from pistorm_imager.core import amigaos                  # noqa: PLC0415
        drive = self.folder / "drive"
        floppy = self.folder / "floppy"
        drive.mkdir(); floppy.mkdir()
        mine = self._icon(2)
        (drive / "Utilities.info").write_bytes(mine)
        (floppy / "drawer.info").write_bytes(self._icon(2) + b"\0" * 8)
        self.assertEqual(amigaos._generic_drawer_icon([drive, floppy]), mine,
                         "the floppies' drawer icon won again")

    def test_the_floppies_are_still_there_to_fall_back_on(self):
        from pistorm_imager.core import amigaos                  # noqa: PLC0415
        floppy = self.folder / "only-floppy"
        floppy.mkdir()
        theirs = self._icon(2) + b"\0" * 8
        (floppy / "drawer.info").write_bytes(theirs)
        self.assertEqual(amigaos._generic_drawer_icon([floppy]), theirs)
        self.assertIsNone(amigaos._generic_drawer_icon([]))

    def test_a_card_with_no_drive_still_gets_icons(self):
        #  Built from floppies alone there is no drive to copy from, and the
        #  drawers must still be visible.
        from pistorm_imager.core import builder                  # noqa: PLC0415
        spec = builder.AmigaPartitionSpec(name="DH0", bootable=True)
        self.assertIsNone(builder._drawer_icons_from_the_drive(spec, Progress()))


class ADistributionsOwnOlderCopyIsReplaced(unittest.TestCase):
    """A prepared drive can carry the same program under its own name.

    ClassicWB FULL keeps SysInfo 3.24 from 1993 in Tools/SysInfo while the
    package installs 4.4 into Utilities/SysInfo, and Directory Opus 4.16 in
    Programs/DirOpus4 beside the package's 4.18.22 in Programs/DirectoryOpus.
    Both copies landed and only one of each was ever opened, because the
    displacement that replaces an older copy matches on path and these sit
    somewhere this build would never write.
    """

    def _fixer(self):
        from pistorm_imager.core import compat                   # noqa: PLC0415
        return compat.Compatibility(Progress())

    def test_the_whole_drawer_goes(self):
        fixer = self._fixer()
        fixer.supersede(["Tools/SysInfo"])
        for path in ("Tools/SysInfo", "Tools/SysInfo/SysInfo",
                     "Tools/SysInfo/Docs/SysInfo.guide"):
            self.assertTrue(fixer.skip(path), path)

    def test_it_does_not_reach_past_the_drawer(self):
        #  The dangerous direction: a prefix match that is not a path
        #  boundary would take Tools/SysInfoExtra with it.
        fixer = self._fixer()
        fixer.supersede(["Tools/SysInfo"])
        for path in ("Tools/SysInfoExtra/SysInfo", "Tools/Other/SysInfo",
                     "Utilities/SysInfo/SysInfo", "Tools/SysInfoDocs"):
            self.assertFalse(fixer.skip(path), path)

    def test_the_newer_copy_this_build_installs_is_untouched(self):
        #  The point of removing theirs is to leave ours.
        fixer = self._fixer()
        fixer.supersede(["Tools/SysInfo"])
        self.assertFalse(fixer.skip("Utilities/SysInfo/SysInfo"))

    def test_it_is_reported_once_not_once_per_file(self):
        fixer = self._fixer()
        fixer.supersede(["Programs/DirOpus4"])
        for path in ("Programs/DirOpus4/DirectoryOpus",
                     "Programs/DirOpus4/Docs/a", "Programs/DirOpus4/libs/b"):
            fixer.skip(path)
        replaced = [f for f in fixer.fixes if "DirOpus4" in str(f)]
        self.assertEqual(len(replaced), 1, replaced)
        self.assertEqual(fixer.superseded_drawers(), ["Programs/DirOpus4"],
                         "the log should name the drawer as the drive does")

    def test_the_package_still_lands_in_the_drawer_it_emptied(self):
        #  Read off a written card: "Programs/iGame left out whole" followed
        #  by "overlay: iGame-v2.6.1/ -> Programs/iGame (0 files)". Removing
        #  the drive's older copy so the chosen one can take its place then
        #  refused the chosen one too, because it lands in the very drawer
        #  being emptied - so the card arrived with a launcher drawer holding
        #  an icon and nothing else.
        from pistorm_imager.core import amigaos, compat, pfs3, rdb  # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-supersede3-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        drive = folder / "drive"
        (drive / "Programs/iGame").mkdir(parents=True)
        (drive / "Programs/iGame/iGame").write_bytes(b"the drive's old one")
        ours = folder / "ours"
        ours.mkdir()
        (ours / "iGame").write_bytes(b"the one that was chosen")

        image = folder / "out.hdf"
        size = 16 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            fixer = compat.Compatibility(Progress())
            fixer.supersede(["Programs/iGame"])
            amigaos.install_tree(volume, drive, "", Progress(), compat=fixer)
            #  What the build does between filling the drive and laying the
            #  packages on top.
            fixer.stop_displacing()
            amigaos.install_tree(volume, ours, "Programs/iGame", Progress(),
                                 compat=fixer, merge=True)
            volume.close()

        with open(image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            entry = back.find("Programs/iGame/iGame")
            self.assertIsNotNone(entry, "the chosen copy never landed")
            self.assertEqual(back.read_file(entry), b"the one that was chosen",
                             "the drive's older copy is what survived")

    def test_a_drawer_overlay_still_merges(self):
        #  Superseding is a separate set from displacement for a reason: MUI's
        #  overlay claims the name System/MUI so a *file* of that name cannot
        #  block it, and must still merge into ClassicWB's own MUI rather
        #  than replace it. Making displacement prefix-match would have
        #  emptied that drawer.
        fixer = self._fixer()
        fixer.displace(["System/MUI"])
        self.assertTrue(fixer.skip("System/MUI"))
        self.assertFalse(fixer.skip("System/MUI/muimaster.library"),
                         "the drive's own MUI files must still be copied")

    def test_nothing_is_removed_unless_the_user_said_so(self):
        #  Nothing about which programs exist is written into the source any
        #  more: the removals are exactly the answers that came back from the
        #  lists, and a build with no answers removes nothing.
        from pistorm_imager.core import builder                  # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x",
                                     package_keys=["whdload", "sysinfo"])
        self.assertEqual(list(config.leave_out), [])
        asked = dataclasses.replace(config, leave_out=["Tools/SysInfo"])
        self.assertEqual(list(asked.leave_out), ["Tools/SysInfo"])

    def test_no_package_names_a_drawer_in_the_source(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        for package in packages.CATALOGUE:
            self.assertFalse(getattr(package, "supersedes", ()),
                             f"{package.key} still carries a hand-written "
                             f"list of drawers to remove")

    def test_the_drawer_and_its_icon_really_go(self):
        #  The unit test asked skip() about files and passed while a card was
        #  built with an empty Tools/SysInfo whose icon was still on the
        #  desktop: copy_volume creates a drawer without consulting skip at
        #  all, and Tools/SysInfo.info is not inside Tools/SysInfo. Both were
        #  found by reading the finished card, so this copies a real volume.
        from pistorm_imager.core import amigaos, compat, rdb     # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-supersede-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        drive = folder / "drive"
        for path in ("Tools/SysInfo/Docs", "Tools/SysInfoExtra", "System/MUI"):
            (drive / path).mkdir(parents=True)
        (drive / "Tools/SysInfo/SysInfo").write_bytes(b"old")
        (drive / "Tools/SysInfo/Docs/guide").write_bytes(b"old")
        (drive / "Tools/SysInfo.info").write_bytes(b"icon")
        (drive / "Tools/SysInfoExtra/keep").write_bytes(b"keep")
        (drive / "System/MUI/muimaster.library").write_bytes(b"keep")

        image = folder / "out.hdf"
        size = 16 * 1024 * 1024
        with open(image, "wb") as handle:
            handle.truncate(size)
        with open(image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Test",
                                         rdb.DOSTYPE_PFS3)
            fixer = compat.Compatibility(Progress())
            fixer.supersede(["Tools/SysInfo"])
            #  A drawer overlay claims its destination the other way, and
            #  that must not stop the drive's own MUI being copied.
            fixer.displace(["System/MUI"])
            amigaos.install_tree(volume, drive, "", Progress(), compat=fixer)
            volume.close()

        from pistorm_imager.core import pfs3                     # noqa: PLC0415
        with open(image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            def there(path):
                return back.find(path) is not None
            self.assertFalse(there("Tools/SysInfo"),
                             "the drawer itself was still created")
            self.assertFalse(there("Tools/SysInfo.info"),
                             "its icon was left on the desktop, opening an "
                             "empty window")
            self.assertFalse(there("Tools/SysInfo/SysInfo"))
            self.assertTrue(there("Tools/SysInfoExtra/keep"),
                            "a drawer with a longer name was taken too")
            self.assertTrue(there("System/MUI/muimaster.library"),
                            "a displaced drawer must still be merged into")

    def test_the_same_through_the_path_a_real_build_uses(self):
        #  A boot drive filled from an .hdf goes through copy_volume, not
        #  install_tree, and that is the path the card was built by. Testing
        #  only the other one is how this shipped.
        from pistorm_imager.core import amigaos, compat, pfs3, rdb  # noqa: PLC0415
        folder = Path(tempfile.mkdtemp(prefix="pistorm-supersede2-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        drive = folder / "drive"
        (drive / "Tools/SysInfo/Docs").mkdir(parents=True)
        (drive / "Tools/SysInfoExtra").mkdir(parents=True)
        (drive / "Tools/SysInfo/SysInfo").write_bytes(b"old")
        (drive / "Tools/SysInfo/Docs/guide").write_bytes(b"old")
        (drive / "Tools/SysInfo.info").write_bytes(b"icon")
        (drive / "Tools/SysInfoExtra/keep").write_bytes(b"keep")

        size = 16 * 1024 * 1024
        source_image = folder / "source.hdf"
        with open(source_image, "wb") as handle:
            handle.truncate(size)
        with open(source_image, "r+b") as handle:
            volume = amigaos.make_volume(handle, 0, size // 512, "Source",
                                         rdb.DOSTYPE_PFS3)
            amigaos.install_tree(volume, drive, "", Progress())
            volume.close()

        target_image = folder / "target.hdf"
        with open(target_image, "wb") as handle:
            handle.truncate(size)
        with open(source_image, "rb") as src, open(target_image, "r+b") as dst:
            reader = pfs3.Pfs3Volume(src, 0)
            volume = amigaos.make_volume(dst, 0, size // 512, "Target",
                                         rdb.DOSTYPE_PFS3)
            fixer = compat.Compatibility(Progress())
            fixer.supersede(["Tools/SysInfo"])
            amigaos.copy_volume(reader, volume, "", Progress(),
                                skip_existing=False, compat=fixer)
            volume.close()

        with open(target_image, "rb") as handle:
            back = pfs3.Pfs3Volume(handle, 0)
            self.assertIsNone(back.find("Tools/SysInfo"))
            self.assertIsNone(back.find("Tools/SysInfo.info"))
            self.assertIsNone(back.find("Tools/SysInfo/Docs/guide"))
            self.assertIsNotNone(back.find("Tools/SysInfoExtra/keep"))


class AHIIsInstalledNotStaged(unittest.TestCase):
    """AHI is a device driver, so it has to be in DEVS: to be any use."""

    def setUp(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        self.packages = packages
        self.ahi = packages.CATALOGUE_BY_KEY["ahi"]

    def _lands(self):
        out = {}
        for inside, dest in self.ahi.download.items:
            out[f"{dest}/{Path(inside).name}"] = inside
        for inside, dest, new in self.ahi.download.rename:
            out[f"{dest}/{new}"] = inside
        return out

    def test_the_device_and_its_driver_reach_devs(self):
        landed = self._lands()
        for path in ("Devs/ahi.device", "Devs/AHI/paula.audio",
                     "Devs/AudioModes/PAULA"):
            self.assertIn(path, landed)

    def test_the_prefs_program_lands_under_the_name_its_icon_uses(self):
        #  The archive holds AHI_MUI and AHI_BGUI side by side, and the icon
        #  is called AHI.info - so whichever is chosen has to be renamed or
        #  the icon points at nothing.
        landed = self._lands()
        self.assertIn("Prefs/AHI", landed)
        self.assertIn("Prefs/AHI.info", landed)
        self.assertTrue(landed["Prefs/AHI"].endswith("AHI_MUI"),
                        landed["Prefs/AHI"])

    def test_the_audio_handler_ships_with_its_mountlist(self):
        #  ClassicWB's Startup-Sequence runs
        #  "C:Mount >NIL: DEVS:DOSDrivers/~(#?.info)", so a DOSDriver whose
        #  handler is missing is an error requester on every boot.
        landed = self._lands()
        if "Devs/DOSDrivers/AUDIO" in landed:
            self.assertIn("L/AHI-Handler", landed,
                          "AUDIO: is mounted at boot and needs its handler")

    def test_the_prefs_dependency_is_declared(self):
        #  AHI Prefs is a MUI program. The BGUI alternative would avoid that
        #  and was passed over because its bgui.library carries floating
        #  point instructions - reasoning that no longer holds, though the
        #  choice does not change: MUI is on the card anyway.
        self.assertIn("mui", self.packages.expand(["ahi"]))

    def test_no_floating_point_reaches_this_machine(self):
        #  The rule for any package shipping a binary: count F-line opcodes,
        #  which are the first word of an FPU instruction.
        import struct                                             # noqa: PLC0415
        cache = self.packages.cache_dir() / "ahiusr_4.18.unpacked"
        if not cache.is_dir():
            self.skipTest("the AHI archive is not unpacked on this machine")
        checked = 0
        for inside, _dest in self.ahi.download.items:
            path = cache / inside
            if not path.is_file() or path.suffix in (".info", ".guide"):
                continue
            data = path.read_bytes()
            if data[:4] != b"\x00\x00\x03\xf3":
                continue                      # not an executable
            checked += 1
            fpu = sum(1 for i in range(0, len(data) - 1, 2)
                      if 0xF200 <= struct.unpack_from(">H", data, i)[0]
                      <= 0xF23F)
            with self.subTest(file=inside):
                self.assertEqual(fpu, 0,
                                 f"{inside} has {fpu} floating point "
                                 f"instruction(s); this asserts which AHI "
                                 f"build was chosen, not that the machine "
                                 f"lacks an FPU - see "
                                 f"TheFpuExplanationWasWrong")
        self.assertTrue(checked, "no AHI binaries were checked")


class SoftwareTheDriveArrivesWithCanBeLeftOut(unittest.TestCase):
    """A ready-made distribution has its own idea of what belongs on a card.

    ClassicWB FULL carries thirty programs in Programs alone, some obsolete,
    some unfinished, some simply not to taste - and the only choice was all
    of it or none. The exclusion chooser that already existed was built for a
    games drive indexed by letter, and asked of a system drive it returned
    fifty-one groups with nothing in them.
    """

    def _reader(self, tree):
        class Entry:
            def __init__(self, name, is_dir):
                self.name, self.is_dir = name, is_dir
                self.anode = self.block = hash(name) & 0xFFFF
        class Reader:
            def listdir(self, where=None):
                if where is None:
                    return [Entry(n, True) for n in tree]
                for name, kids in tree.items():
                    if (hash(name) & 0xFFFF) == where:
                        return [Entry(k, d) for k, d in kids]
                return []
        return Reader()

    def test_only_the_drawers_software_lives_in_are_offered(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        found = content.installed_programs(self._reader({
            "Programs": [("FinalWriter", True), ("ReadMe", False)],
            "WBGames": [("Boum", True)],
            #  Not offered: these hold Workbench's own commands, and a list
            #  offering to delete Tools/Commodities is a trap.
            "Tools": [("Commodities", True)],
            "Utilities": [("Catalogs", True)],
            "Libs": [("mui", True)],
            #  On a system drive these are the letter drawers a distribution
            #  makes for a games partition, not games.
            "Games": [("A", True), ("B", True)],
        }))
        self.assertEqual(found, [("Programs", "FinalWriter"),
                                 ("WBGames", "Boum")])

    def test_a_loose_file_is_not_offered(self):
        #  Only drawers: removing one command out of Programs is not worth a
        #  list sixty rows long.
        from pistorm_imager.core import content                  # noqa: PLC0415
        found = content.installed_programs(self._reader({
            "Programs": [("Find", True), ("Find.info", False)]}))
        self.assertEqual(found, [("Programs", "Find")])

    def test_what_was_unticked_is_left_out_whatever_else_is_set(self):
        #  Replacing an older copy is governed by a switch; leaving software
        #  out is not - it was asked for by name.
        from pistorm_imager.core import builder                  # noqa: PLC0415
        for replace in (True, False):
            config = builder.BuildConfig(
                target="/tmp/x", replace_older_software=replace,
                leave_out=["Programs/FinalWriter"])
            self.assertIn("Programs/FinalWriter", config.leave_out)

    def test_it_goes_by_the_route_that_takes_the_icon_too(self):
        #  The same rule that removes a superseded drawer, so the drawer, its
        #  contents and its .info all go - a leftover icon opening an empty
        #  window is what that rule was fixed for.
        from pistorm_imager.core import compat                   # noqa: PLC0415
        fixer = compat.Compatibility(Progress())
        fixer.supersede(["Programs/FinalWriter"])
        for path in ("Programs/FinalWriter",
                     "Programs/FinalWriter/FinalWriter",
                     "Programs/FinalWriter.info"):
            self.assertTrue(fixer.skip(path), path)
        self.assertTrue(fixer.skip_drawer("Programs/FinalWriter"))
        self.assertFalse(fixer.skip("Programs/FinalWriterPro/x"))

    def test_the_real_distribution_offers_what_it_should(self):
        from pistorm_imager.core import amigaos, content         # noqa: PLC0415
        image = Path.home() / "Downloads/ClassicWB_FULL_v28/System.hdf"
        if not image.exists():
            self.skipTest("ClassicWB FULL is not on this machine")
        reader, _label = amigaos.open_amiga_volume(str(image), "")
        try:
            found = content.installed_programs(reader)
        finally:
            try:
                reader.f.close()
            except Exception:                                    # noqa: BLE001
                pass
        drawers = {drawer for drawer, _name in found}
        self.assertEqual(drawers, {"Programs", "WBGames"})
        names = {name for _drawer, name in found}
        self.assertIn("FinalWriter", names)
        self.assertIn("Boum", names)
        for never in ("Commodities", "Catalogs", "A", "B"):
            self.assertNotIn(never, names)


class SoftwareThatCannotWorkIsFlagged(unittest.TestCase):
    """A distribution carries software written for the machine it was built on.

    ClassicWB's FMSsys is the example the user named: MountFMS does
    "assign FMS: A-Programs:FMSsys" and "mount FF0:", and a card built here
    has neither an A-Programs: volume nor a DEVS:DOSDrivers/FF0. So it asks
    a question, fails, and nothing says why. Only what can be shown from the
    files counts - a binary for another processor, a device that will not be
    there, a volume that will not exist.
    """

    def _reader(self, files):
        """A volume made of the paths given, with drawers implied by them."""
        dirs = set()
        for path in files:
            parts = path.split("/")
            for depth in range(1, len(parts)):
                dirs.add("/".join(parts[:depth]))

        class Entry:
            def __init__(self, path, is_dir):
                self.path, self.name = path, path.rpartition("/")[2]
                self.is_dir = is_dir
                self.anode = self.block = abs(hash(path)) & 0xFFFFFF

        by_locator = {}
        def entry(path, is_dir):
            made = Entry(path, is_dir)
            by_locator[made.anode] = path
            return made

        class Reader:
            def listdir(self, where=None):
                parent = "" if where is None else by_locator.get(where, "\0")
                out = []
                for path in sorted(dirs | set(files)):
                    head, _, tail = path.rpartition("/")
                    if head == parent and tail:
                        out.append(entry(path, path in dirs))
                return out
            def find(self, path):
                if path in dirs: return entry(path, True)
                if path in files: return entry(path, False)
                return None
            def read_file(self, e):
                return files.get(getattr(e, "path", ""), b"")
        return Reader()

    def _drive(self, script):
        return self._reader({"Programs/Thing/DoIt": script})

    def test_a_missing_device_is_reported(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        found = content.cannot_work(self._drive(b"mount FF0:\n"),
                                    volumes=["sys"], dosdrivers=["AUDIO"])
        self.assertEqual(len(found), 1)
        self.assertIn("FF0", found[0].reasons[0])

    def test_a_device_that_is_there_is_not_reported(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        self.assertEqual(content.cannot_work(self._drive(b"mount FF0:\n"),
                                             volumes=["sys"],
                                             dosdrivers=["FF0"]), [])

    def test_a_missing_volume_is_reported(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        found = content.cannot_work(
            self._drive(b"assign FMS: A-Programs:FMSsys\n"),
            volumes=["sys", "games"], dosdrivers=[])
        self.assertEqual(len(found), 1)
        self.assertIn("A-Programs", found[0].reasons[0])

    def test_a_volume_this_card_will_have_is_not_reported(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        self.assertEqual(content.cannot_work(
            self._drive(b"assign X: Games:stuff\n"),
            volumes=["sys", "games"], dosdrivers=[]), [])

    def test_a_binary_for_another_processor_is_reported(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        found = content.cannot_work(self._drive(b"\x7fELF and the rest"),
                                    volumes=["sys"], dosdrivers=[])
        self.assertEqual(len(found), 1)
        self.assertIn("another processor", found[0].reasons[0])

    def test_documentation_is_not_evidence(self):
        #  A guide explaining how to mount PC: is not a script that tries to,
        #  and quoting one is how a check like this stops being believed.
        from pistorm_imager.core import content                  # noqa: PLC0415
        reader = self._reader(
            {"Programs/Thing/Notes.guide": b"you can mount PC: like so"})
        self.assertEqual(content.cannot_work(reader, ["sys"], []), [])

    def test_a_programs_own_binary_is_left_alone(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        reader = self._reader(
            {"Programs/Thing/Thing": b"\x00\x00\x03\xf3 a 68k program"})
        self.assertEqual(content.cannot_work(reader, ["sys"], []), [])

    def test_the_drives_own_assigns_count_as_volumes(self):
        #  A distribution makes its own assigns; calling those missing would
        #  condemn most of what it ships.
        from pistorm_imager.core import content                  # noqa: PLC0415
        class Reader:
            def find(self, path):
                class E: name, is_dir = path, False
                return E() if path == "S/User-Startup" else None
            def read_file(self, _e):
                return b"Assign >NIL: A-Programs: SYS:Programs\n"
            def listdir(self, where=None): return []
        found = content.volumes_on_the_card(Reader(), ["DH0", "Games"])
        self.assertIn("a-programs", found)
        self.assertIn("games", found)
        self.assertIn("sys", found)

    def test_assigns_made_by_a_script_the_startup_runs_are_seen(self):
        #  ClassicWB's User-Startup does "Execute S:Assign-Startup", and that
        #  is where A-Programs:, A-Games: and the rest are made. Reading only
        #  the two obvious files said those volumes did not exist, and called
        #  perfectly good software broken.
        from pistorm_imager.core import content                  # noqa: PLC0415
        pages = {
            "S/User-Startup": b"Execute S:Assign-Startup\n",
            "S/Assign-Startup": b"Assign >NIL: A-Programs: SYS:Programs\n",
        }
        class Entry:
            def __init__(self, name): self.name, self.is_dir = name, False
        class Reader:
            def find(self, path):
                return Entry(path) if path in pages else None
            def read_file(self, e): return pages[e.name]
            def listdir(self, _where=None): return []
        found = content.volumes_on_the_card(Reader(), ["DH0"])
        self.assertIn("a-programs", found)

    def test_a_script_running_itself_does_not_hang(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        class Entry:
            def __init__(self, name): self.name, self.is_dir = name, False
        class Reader:
            def find(self, path):
                return Entry(path) if path.startswith("S/") else None
            def read_file(self, _e): return b"Execute S:User-Startup\n"
            def listdir(self, _where=None): return []
        self.assertIn("sys", content.volumes_on_the_card(Reader(), []))

    def test_it_finds_what_the_user_pointed_at(self):
        from pistorm_imager.core import amigaos, content          # noqa: PLC0415
        image = Path.home() / "Downloads/ClassicWB_FULL_v28/System.hdf"
        if not image.exists():
            self.skipTest("ClassicWB FULL is not on this machine")
        reader, _label = amigaos.open_amiga_volume(str(image), "")
        try:
            volumes = content.volumes_on_the_card(
                reader, ["DH0", "Games", "Demos", "Work"])
            entry = reader.find("Devs/DOSDrivers")
            drivers = ([e.name for e in reader.listdir(content._locator(entry))]
                       if entry is not None else [])
            found = content.cannot_work(reader, volumes, drivers)
        finally:
            try:
                reader.f.close()
            except Exception:                                     # noqa: BLE001
                pass
        drawers = {b.drawer for b in found}
        self.assertIn("Programs/FMSsys", drawers)
        #  And it stays quiet about the thirty-five that are fine.
        self.assertLess(len(drawers), 6, f"too eager: {sorted(drawers)}")



class AnIconsToolHasToBeFindable(unittest.TestCase):
    """Workbench runs the tool an icon names, and does not search for it.

    ClassicWB's def_project.info - the icon every file falls back on - names
    simply "MultiView", with no path. Double-clicking a file found nothing,
    while def_view.info beside it says SYS:Utilities/MultiView and works.
    Reported as "MultiView is installed, but no app can find it".
    """

    def _icon(self, tool):
        from pistorm_imager.core import amigainfo                # noqa: PLC0415
        import struct                                            # noqa: PLC0415
        data = bytearray(amigainfo.DISKOBJECT_SIZE)
        struct.pack_into(">H", data, 0, amigainfo.MAGIC)
        struct.pack_into(">H", data, 2, 1)
        data[amigainfo.TYPE_OFFSET] = 4                          # a project
        blank = bytes(data) + struct.pack(">I", 4)
        return amigainfo.set_default_tool(blank, tool)

    def _fixer(self, programs):
        from pistorm_imager.core import compat                   # noqa: PLC0415
        fixer = compat.Compatibility(Progress())
        fixer.knows_where(programs)
        return fixer

    def test_a_bare_tool_is_given_its_path(self):
        from pistorm_imager.core import amigainfo                # noqa: PLC0415
        fixer = self._fixer({"multiview": "SYS:Utilities/MultiView"})
        fixed = fixer.offer("Prefs/Env-Archive/Sys/def_project.info",
                            self._icon("MultiView"))
        self.assertEqual(amigainfo.read_default_tool(fixed),
                         "SYS:Utilities/MultiView")

    def test_a_tool_that_already_has_one_is_left_alone(self):
        fixer = self._fixer({"multiview": "SYS:Utilities/MultiView"})
        icon = self._icon("SYS:Utilities/MultiView")
        self.assertEqual(fixer.offer("Prefs/Env-Archive/Sys/def_view.info",
                                     icon), icon)

    def test_a_name_nothing_answers_to_is_left_alone(self):
        #  Guessing at a path is worse than leaving it as it was.
        fixer = self._fixer({"multiview": "SYS:Utilities/MultiView"})
        icon = self._icon("SomethingElse")
        self.assertEqual(fixer.offer("Prefs/Env-Archive/Sys/def_x.info",
                                     icon), icon)

    def test_only_default_icons_are_touched(self):
        fixer = self._fixer({"multiview": "SYS:Utilities/MultiView"})
        icon = self._icon("MultiView")
        self.assertEqual(fixer.offer("Utilities/Something.info", icon), icon)

    def test_an_icon_with_no_program_beside_it_still_says_where(self):
        #  ClassicWB's Utilities holds MultiView.info and no MultiView: it
        #  expects the Workbench floppies to supply one, and this build does
        #  - but only after these icons have been copied.
        from pistorm_imager.core import content                  # noqa: PLC0415
        class Entry:
            def __init__(self, name, is_dir=False):
                self.name, self.is_dir = name, is_dir
                self.anode = self.block = abs(hash(name)) & 0xFFFF
        class Reader:
            def find(self, path):
                return Entry(path, True) if path == "Utilities" else None
            def listdir(self, _where=None):
                return [Entry("MultiView.info"), Entry("Clock.info"),
                        Entry("Say")]
        found = content.programs_by_name(Reader())
        self.assertEqual(found["multiview"], "SYS:Utilities/MultiView")
        self.assertEqual(found["say"], "SYS:Utilities/Say")

    def test_the_real_distribution_is_repaired(self):
        from pistorm_imager.core import amigaos, amigainfo, content  # noqa: PLC0415
        image = Path.home() / "Downloads/ClassicWB_FULL_v28/System.hdf"
        if not image.exists():
            self.skipTest("ClassicWB FULL is not on this machine")
        reader, _label = amigaos.open_amiga_volume(str(image), "")
        try:
            fixer = self._fixer(content.programs_by_name(reader))
            entry = reader.find("Prefs/Env-Archive/Sys/def_project.info")
            before = reader.read_file(entry)
            self.assertEqual(amigainfo.read_default_tool(before), "MultiView")
            after = fixer.offer("Prefs/Env-Archive/Sys/def_project.info",
                                before)
            self.assertEqual(amigainfo.read_default_tool(after),
                             "SYS:Utilities/MultiView")
        finally:
            try:
                reader.f.close()
            except Exception:                                     # noqa: BLE001
                pass


class TheDaemonGoesInWBStartupNotTheEditor(unittest.TestCase):
    """FullPalette's two programs are the other way round from how they read.

    The archive's own installer says it: "FPPrefs (the FullPalette daemon
    that is run in the Startup-sequence)". FullPalette is the *editor* - its
    strings are Palette Preferences, Load, Save - and it was the one going
    into WBStartup, so the palette editor opened on every single boot.
    """

    def _lands(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        download = packages.CATALOGUE_BY_KEY["fullpalette"].download
        out = {f"{dest}/{Path(inside).name}": inside
               for inside, dest in download.items}
        out.update({f"{dest}/{new}": inside
                    for inside, dest, new in download.rename})
        return out

    def test_the_daemon_is_what_starts_at_boot(self):
        landed = self._lands()
        self.assertIn("WBStartup/FPPrefs", landed)
        self.assertNotIn("WBStartup/FullPalette", landed,
                         "the editor was going into WBStartup again")

    def test_the_editor_goes_where_editors_go(self):
        landed = self._lands()
        self.assertIn("Prefs/FullPalette", landed)
        self.assertIn("Prefs/FullPalette.info", landed)

    def test_the_daemon_has_an_icon_or_it_never_runs(self):
        landed = self._lands()
        self.assertIn("WBStartup/FPPrefs.info", landed)


class StartupLinesAreNeitherWrongNorRepeated(unittest.TestCase):
    """Two faults in the lines this build adds to S:User-Startup.

    Birdie's line said "C:Run", and there is no C:Run - Run is one of the
    shell's ROM-internal commands and AmigaOS 3.1 ships no file for it. So
    the line failed on every boot and Birdie never started. ClassicWB's own
    User-Startup says "Run >NIL: C:XpkMasterPrefs", which is the form that
    works.

    And ClassicWB starts FBlit, FText and BlazeWCP from its Startup-Sequence
    already, so the lines added for those started each of them a second time.
    """

    BOOT = ("IF EXISTS C:BlazeWCP\n C:BlazeWCP\n"
            "IF EXISTS SYS:System/FBlit/FBlit\n"
            " SYS:System/FBlit/FBlit\n SYS:System/FBlit/FText\n")

    def test_run_is_never_given_a_path(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        for package in packages.CATALOGUE:
            for line in package.startup:
                with self.subTest(package=package.key):
                    self.assertNotIn("C:Run", line,
                                     "Run is a ROM command, not a file")

    def test_birdie_still_runs_detached(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        line = packages.CATALOGUE_BY_KEY["birdie"].startup[0]
        self.assertTrue(line.startswith("Run "), line)
        self.assertIn("C:Birdie", line)

    def _birdie_credit(self):
        """A build in which Birdie's patterns really were installed.

        Its line names them, and a line whose files are missing is dropped, so
        the pairs the build resolved have to be supplied to see the line at
        all.
        """
        from pistorm_imager.core import packages                 # noqa: PLC0415
        drawer = Path(self.tmp.name) / "Patterns"
        drawer.mkdir(exist_ok=True)
        (drawer / "001.jpg").write_bytes(b"\xff\xd8pattern")
        (drawer / "002.jpg").write_bytes(b"\xff\xd8pattern")
        _placeholder, destination, _limit = \
            packages.CATALOGUE_BY_KEY["birdie"].startup_files
        return {(str(drawer), destination): "birdie"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_line_the_drive_already_runs_is_left_out(self):
        from pistorm_imager.core import builder                  # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x",
                                     package_keys=["fblit", "ftext",
                                                   "blazewcp", "birdie"])
        with_drive = builder._package_startup_lines(
            config, self.BOOT, credit=self._birdie_credit())
        self.assertNotIn("C:FBlit >NIL:", with_drive)
        self.assertNotIn("C:FText >NIL:", with_drive)
        self.assertFalse(any("BlazeWCP" in line for line in with_drive))
        #  Birdie is not started by that drive, so its line stays.
        self.assertTrue(any("C:Birdie" in line for line in with_drive))

    def test_birdie_is_given_the_patterns_it_installed(self):
        """Started with no patterns, Birdie opens its about window.

        That is not a guess: the window's title string inside the binary is
        "About Birdie 2000", and the branch that opens it is the one taken when
        the PATTERNS argument is empty. The card built before this fix ran
        "Run >NIL: C:Birdie" with nothing after it, so the about box was on the
        desktop after every single boot and no border was ever patterned.
        """
        from pistorm_imager.core import builder                  # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x",
                                     package_keys=["birdie"])
        lines = builder._package_startup_lines(
            config, credit=self._birdie_credit())
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("SYS:Prefs/Presets/Birdie/001.jpg", lines[0])
        #  The whole drawer is not handed over: each pattern is held in three
        #  versions, and every window would get one at random.
        self.assertNotIn("002.jpg", lines[0])

    def test_a_line_that_needs_files_is_dropped_rather_than_run_bare(self):
        #  The failure this guards against is the line being written with its
        #  placeholder unfilled, or with nothing where the files should be -
        #  which is exactly the command that opened the about window.
        from pistorm_imager.core import builder                  # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x",
                                     package_keys=["birdie"])
        self.assertEqual(builder._package_startup_lines(config, credit={}), [])

    def test_no_line_ever_reaches_the_card_with_a_placeholder_in_it(self):
        """Every ``{...}`` in a startup line is one the build can fill.

        A placeholder nobody declared would be passed to the program as a
        literal argument, which is the same silent kind of wrong as no argument
        at all.

        Two kinds are declarable: one the *archive* fills, named by
        ``startup_files``, and one the *hardware* fills, named in
        ``packages`` itself because nothing near the catalogue can know it.
        """
        from pistorm_imager.core import packages                 # noqa: PLC0415
        hardware = {packages.USB_UNIT}
        for package in packages.CATALOGUE:
            declared = hardware | ({package.startup_files[0]}
                                   if package.startup_files else set())
            for line in package.startup:
                with self.subTest(package=package.key):
                    self.assertEqual(set(re.findall(r"{([^}]*)}", line)) - declared,
                                     set())
            if package.startup_files:
                with self.subTest(package=package.key):
                    self.assertTrue(
                        any("{" + package.startup_files[0] + "}" in line
                            for line in package.startup),
                        "declares files for a startup line that never uses them")

    def test_without_a_drive_every_line_is_written(self):
        from pistorm_imager.core import builder                  # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x",
                                     package_keys=["fblit", "ftext"])
        self.assertIn("C:FBlit >NIL:",
                      builder._package_startup_lines(config, ""))

    def test_a_block_of_assigns_is_never_mistaken_for_a_command(self):
        #  MUI's lines are all assigns inside an IF, so it names no command
        #  and cannot be dropped. Judging this per line rather than per
        #  package matched "System" in SYS:System/FBlit and threw MUI's
        #  assigns away, which would have taken every MUI program with them.
        from pistorm_imager.core import builder, packages        # noqa: PLC0415
        mui = packages.CATALOGUE_BY_KEY["mui"].startup
        self.assertEqual(builder._commands_run(mui), [])
        config = builder.BuildConfig(target="/tmp/x", package_keys=["mui"])
        lines = builder._package_startup_lines(config, self.BOOT)
        self.assertTrue(any("Assign" in line and "MUI:" in line
                            for line in lines), lines)

    def test_all_of_a_packages_commands_have_to_be_running(self):
        from pistorm_imager.core import builder                  # noqa: PLC0415
        self.assertTrue(builder._already_started(["fblit"], self.BOOT))
        self.assertFalse(builder._already_started(["fblit", "birdie"],
                                                  self.BOOT))
        self.assertFalse(builder._already_started([], self.BOOT))

    def test_a_longer_name_is_not_a_match(self):
        from pistorm_imager.core import builder                  # noqa: PLC0415
        self.assertFalse(builder._already_started(
            ["fblit"], "C:FBlitTool\n"))


class TheADFHelperIsClickable(unittest.TestCase):
    """The archive ships no Workbench front end at all.

    Its own scripts want a Shell and a filename, and the author's suggestion
    was to drive them from ToolsDaemon or DOpus. So this package writes a
    small script of its own that asks for the file with RequestFile, and
    borrows an icon from the archive to make it double-clickable.
    """

    def test_the_helper_is_clickable_and_named_for_its_icon(self):
        #  Workbench pairs a file with the icon of the same name plus .info.
        #  A script called MountADF beside an icon called anything else is
        #  two things that do nothing, and nothing says so.
        from pistorm_imager.core import packages                 # noqa: PLC0415
        adf = packages.CATALOGUE_BY_KEY["adfdevice"].download
        written = {item.name: item.destination for item in adf.write}
        self.assertIn("MountADF", written)
        for _inside, dest, icon, tool in adf.retool:
            self.assertEqual(icon, "MountADF.info")
            self.assertEqual(dest, written["MountADF"],
                             "the icon has to land in the same drawer")
            self.assertEqual(tool, "IconX",
                             "IconX is what runs a script from Workbench")

    def test_the_helper_hands_over_to_the_archives_own_script(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        adf = packages.CATALOGUE_BY_KEY["adfdevice"]
        text = next(item.text for item in adf.download.write
                    if item.name == "MountADF")
        self.assertIn(".key NAME/F", text.splitlines()[0],
                      "without a .key line <NAME> is never substituted")
        self.assertIn("RequestFile", text)
        target = "SYS:Utilities/ADF_Device/Insert.script"
        self.assertIn(target, text)
        landed = {f"{dest}/{Path(src).name}"
                  for src, dest in adf.download.items}
        self.assertIn(target.removeprefix("SYS:"), landed,
                      "the script it calls has to be one this package installs")

    def test_a_retooled_icon_keeps_working_as_an_icon(self):
        #  Rewriting the DefaultTool moves everything after it. Getting that
        #  wrong leaves an icon Workbench cannot read, which looks exactly
        #  like the file having no icon at all.
        from pistorm_imager.core import amigainfo, packages       # noqa: PLC0415
        cache = packages.cache_dir() / "ADF_Device.unpacked"
        if not cache.is_dir():
            self.skipTest("the ADF Device archive is not unpacked here")
        source = cache / "ADF_Device_v1.3/ADF_Device.guide.info"
        original = source.read_bytes()
        before = amigainfo.read_tooltypes(original)
        after = amigainfo.set_default_tool(original, "IconX")
        self.assertEqual(amigainfo.read_default_tool(after), "IconX")
        self.assertEqual(amigainfo.read_tooltypes(after), before,
                         "the tool types moved or were lost")

    def test_setting_the_tool_twice_does_not_grow_the_icon(self):
        from pistorm_imager.core import amigainfo, packages       # noqa: PLC0415
        cache = packages.cache_dir() / "ADF_Device.unpacked"
        if not cache.is_dir():
            self.skipTest("the ADF Device archive is not unpacked here")
        data = (cache / "ADF_Device_v1.3/ADF_Device.guide.info").read_bytes()
        once = amigainfo.set_default_tool(data, "IconX")
        twice = amigainfo.set_default_tool(once, "IconX")
        self.assertEqual(once, twice)

    def test_an_icon_it_cannot_read_is_left_out_not_mangled(self):
        from pistorm_imager.core import amigainfo                 # noqa: PLC0415
        with self.assertRaises(amigainfo.InfoError):
            amigainfo.set_default_tool(b"\x89PNG\r\n\x1a\n" + b"\0" * 200,
                                       "IconX")


class OlderCopiesAreDiscoveredNotDeclared(unittest.TestCase):
    """Which programs exist is never written into this source.

    The candidates used to be a curated tuple on each package - two entries,
    checked by hand against ClassicWB FULL v28 and correct for nothing else.
    Build on another distribution and the feature found nothing and said
    nothing, which is the shape of failure this project keeps meeting.

    The names now come from the archives the chosen packages install, and the
    drive is searched for them.
    """

    def test_the_names_come_from_the_archives(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        wanted, filling = packages.principal_programs(["sysinfo"])
        if not wanted:
            self.skipTest("the SysInfo archive is not cached on this machine")
        self.assertIn("sysinfo", wanted)
        key, label, version = wanted["sysinfo"]
        self.assertEqual(key, "sysinfo")
        self.assertIsNotNone(version, "its own version has to be readable")
        self.assertTrue(filling)

    def test_only_principal_programs_are_matched(self):
        #  Matching every file inside a package's tree made a PFS3 tool in
        #  MyFiles look like a duplicate of something buried in Visage, and
        #  the version comparison made it look certain.
        from pistorm_imager.core import packages                 # noqa: PLC0415
        wanted, _filling = packages.principal_programs(["visage"])
        if not wanted:
            self.skipTest("the Visage archive is not cached on this machine")
        self.assertIn("visage", wanted)
        self.assertLess(len(wanted), 8,
                        f"too many names to match safely: {sorted(wanted)}")

    def _reader(self, files):
        class Entry:
            def __init__(self, name):
                self.name, self.is_dir = name, False
        class Reader:
            def walk(self):
                return [(path, Entry(path.rpartition("/")[2]))
                        for path in files]
            def read_file(self, entry):
                return files[[p for p in files
                              if p.endswith("/" + entry.name)][0]]
        return Reader()

    def test_ours_has_to_be_provably_newer_to_be_offered(self):
        from pistorm_imager.core import content                  # noqa: PLC0415
        older = b"\x00\x00\x03\xf3$VER: Thing 1.2 (1993)"
        same = b"\x00\x00\x03\xf3$VER: Thing 4.4 (2020)"
        for body, certain in ((older, True), (same, False)):
            with self.subTest(certain=certain):
                found = content.find_duplicates(
                    self._reader({"Programs/Thing/Thing": body}),
                    {"thing": ("pkg", "Thing", (4, 4))})
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0].certain, certain)

    def test_a_copy_with_no_readable_version_is_not_offered(self):
        #  Removing a drawer whole on a name match alone is how ClassicWB's
        #  System/FBlit - the same build as the package, plus an FBlitGUI it
        #  does not ship - would be taken away.
        from pistorm_imager.core import content                  # noqa: PLC0415
        found = content.find_duplicates(
            self._reader({"Programs/Thing/Thing": b"\x00\x00\x03\xf3no version"}),
            {"thing": ("pkg", "Thing", (4, 4))})
        self.assertEqual(found, [])

    def test_a_system_drawer_is_never_the_thing_removed(self):
        #  Reachable only where a program shares its name with the drawer it
        #  sits in - a file called "Tools" inside Tools - but that is exactly
        #  the case where the naming rule would say yes and the answer is no.
        from pistorm_imager.core import content                  # noqa: PLC0415
        body = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        for drawer in ("C", "Libs", "S", "Tools", "Devs", "WBStartup"):
            with self.subTest(drawer=drawer):
                self.assertEqual(
                    content.find_duplicates(
                        self._reader({f"{drawer}/{drawer}": body}),
                        {drawer.lower(): ("p", drawer, (4, 4))}),
                    [], f"{drawer} would have been removed whole")

    def test_a_drawer_this_build_fills_is_never_offered(self):
        #  Our MUI overlay merges into the drive's own System/MUI, so every
        #  class in it matches by name and none of them is a duplicate.
        from pistorm_imager.core import content                  # noqa: PLC0415
        body = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        files = {"System/MUI/Thing/Thing": body}
        self.assertEqual(
            content.find_duplicates(self._reader(files),
                                    {"thing": ("p", "Thing", (4, 4))},
                                    filling=["System/MUI"]), [])
        self.assertEqual(len(content.find_duplicates(
            self._reader(files), {"thing": ("p", "Thing", (4, 4))})), 1)

    def test_one_row_per_drawer(self):
        #  A drawer named for one program can still hold others the packages
        #  install; the drawer is what goes, so it is named once.
        from pistorm_imager.core import content                  # noqa: PLC0415
        old = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        found = content.find_duplicates(
            self._reader({"Programs/Thing/Thing": old,
                          "Programs/Thing/Other": old}),
            {"thing": ("p", "Thing", (4, 4)), "other": ("p", "Other", (4, 4))})
        self.assertEqual([d.drawer for d in found], ["Programs/Thing"])

    def test_the_drawer_has_to_be_named_for_the_program(self):
        #  What goes is the whole drawer, so a program sitting inside
        #  somebody else's is not a duplicate of anything. Without this the
        #  search offered to delete Programs/DiskSalv, because Picasso96
        #  ships an "Installer" and DiskSalv's drawer has one too - and
        #  Tools/Commodities, holding Exchange, Blanker and CrossDOS,
        #  because Commodore's ClickToFront commodity lives in it.
        from pistorm_imager.core import content                  # noqa: PLC0415
        old = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        offered = content.find_duplicates(
            self._reader({"Programs/Thing/Thing": old}),
            {"thing": ("p", "Thing", (4, 4))})
        self.assertEqual([d.drawer for d in offered], ["Programs/Thing"])
        for elsewhere in ("Programs/DiskSalv/Thing",
                          "Tools/Commodities/Thing",
                          "Programs/Other/Sub/Thing"):
            with self.subTest(where=elsewhere):
                self.assertEqual(
                    content.find_duplicates(self._reader({elsewhere: old}),
                                            {"thing": ("p", "Thing", (4, 4))}),
                    [], f"{elsewhere} is not a drawer about Thing")

    def test_a_newer_copy_on_the_drive_is_never_offered_by_default(self):
        #  ClassicWB's Scalos is 39.222 against the package's 39.218, so
        #  removing it would be a downgrade.
        from pistorm_imager.core import content                  # noqa: PLC0415
        newer = b"\x00\x00\x03\xf3$VER: Thing 9.9 (2020)"
        found = content.find_duplicates(
            self._reader({"Programs/Thing/Thing": newer}),
            {"thing": ("p", "Thing", (4, 4))})
        self.assertEqual(len(found), 1)
        self.assertFalse(found[0].certain)
        self.assertGreater(found[0].theirs, found[0].ours)

    #  ------------------------------------------------------------------
    #  A whole-drawer package landing on a drawer the drive already has.
    #
    #  Found on a finished card: AWeb was ticked and the card carried
    #  ClassicWB's AWeb-II 3.4APL, with a scatter of the chosen 3.5.09 files
    #  over the top. Three separate faults had to line up for that, and each
    #  is guarded below.

    def test_a_drawer_may_carry_a_suffix_the_program_does_not(self):
        """ClassicWB keeps AWeb in Programs/AWeb_APL."""
        from pistorm_imager.core import content                  # noqa: PLC0415
        old = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        found = content.find_duplicates(
            self._reader({"Programs/Thing_APL/Thing": old}),
            {"thing": ("p", "Thing", (4, 4))})
        self.assertEqual([d.drawer for d in found], ["Programs/Thing_APL"])

    def test_but_a_longer_name_is_still_a_different_program(self):
        """The separator is what keeps the looser match honest."""
        from pistorm_imager.core import content                  # noqa: PLC0415
        old = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        for drawer in ("Programs/Things", "Programs/Thingamajig"):
            with self.subTest(drawer=drawer):
                self.assertEqual(
                    content.find_duplicates(
                        self._reader({drawer + "/Thing": old}),
                        {"thing": ("p", "Thing", (4, 4))}),
                    [], f"{drawer} is not a drawer about Thing")

    def test_the_drawer_this_build_fills_is_where_the_clash_is(self):
        """The case both sides declined to handle.

        find_duplicates skipped it, on the reasoning that a copy in the same
        place is an older file that displacement replaces. It is not:
        _landing_paths deliberately declines to displace anything inside a
        drawer, because a drawer is merged into what is already there. So
        the drive's copy landed first, was never overwritten, and won.
        """
        from pistorm_imager.core import content                  # noqa: PLC0415
        old = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        found = content.find_duplicates(
            self._reader({"Programs/Thing/Thing": old}),
            {"thing": ("p", "Thing", (4, 4))},
            filling=["Programs/Thing"])
        self.assertEqual([d.drawer for d in found], ["Programs/Thing"],
                         "a clash at the top of a filled drawer is real")

    def test_deeper_inside_a_filled_drawer_still_merges_harmlessly(self):
        """Which is why the exclusion exists at all: the MUI overlay merges
        into the drive's own System/MUI and every class in it matches."""
        from pistorm_imager.core import content                  # noqa: PLC0415
        old = b"\x00\x00\x03\xf3$VER: Thing 1.0 (1993)"
        self.assertEqual(
            content.find_duplicates(
                self._reader({"System/MUI/Thing/Thing": old}),
                {"thing": ("p", "Thing", (4, 4))},
                filling=["System/MUI"]),
            [], "a copy deeper in a merged drawer is not a duplicate")

    def test_a_file_landing_in_a_drawer_does_not_fill_it(self):
        """What made the detector inert nearly everywhere.

        ``filling`` took the destination of every overlay pair, so a package
        dropping its icon beside its drawer put the bare parent - Programs,
        Utilities, Audio, System, Prefs, Storage - into the set, and
        everything beneath it was then skipped.
        """
        from pistorm_imager.core import packages                 # noqa: PLC0415
        _wanted, filling = packages.principal_programs(["aweb"])
        if not filling:
            self.skipTest("the archives are not cached on this machine")
        bare = sorted(d for d in filling if d and "/" not in d)
        self.assertNotIn("Programs", bare,
                         "a lone .info landing in Programs does not fill it")

    def test_a_version_cookie_past_the_first_pages_is_still_found(self):
        """AWeb APL 3.5.09 is 695,848 bytes and carries its $VER: at 493,908,
        so a 200,000-byte window read it as claiming no version at all."""
        from pistorm_imager.core import content                  # noqa: PLC0415
        body = (b"\x00\x00\x03\xf3" + b"\x00" * 600000
                + b"$VER: Thing 3.5 (2007)")
        self.assertEqual(content.version_of(body), (3, 5))

    def test_it_finds_what_the_hand_written_list_used_to(self):
        #  The real check: discovery on the real distribution must reach the
        #  same answer the curated entry did, and no more.
        from pistorm_imager.core import amigaos, content, packages  # noqa: PLC0415
        image = Path.home() / "Downloads/ClassicWB_FULL_v28/System.hdf"
        if not image.exists():
            self.skipTest("ClassicWB FULL is not on this machine")
        wanted, filling = packages.principal_programs(
            ["sysinfo", "fblit", "ftext", "freewheel", "visage", "whdload"])
        if not wanted:
            self.skipTest("the archives are not cached on this machine")
        reader, _label = amigaos.open_amiga_volume(str(image), "")
        try:
            found = content.find_duplicates(reader, wanted, filling)
        finally:
            try:
                reader.f.close()
            except Exception:                                    # noqa: BLE001
                pass
        offered = [d.drawer for d in found if d.certain]
        self.assertIn("Tools/SysInfo", offered)
        #  And the ones a name match would have got wrong stay out.
        self.assertNotIn("System/FBlit", [d.drawer for d in found])
        self.assertNotIn("System/FWheel", [d.drawer for d in found])


class NothingShipsABinaryThisMachineCannotRun(unittest.TestCase):
    """AmigaOS 3.1 loads HUNK executables. It cannot load ELF.

    Directory Opus 4 was in the catalogue for a long time as Aminet's
    DirectoryOpus-4.18.22.lha, which is listed "Architecture:
    ppc-amigaos >= 4.0.0" - the AmigaOS 4 PowerPC port. Its DirectoryOpus
    binary begins \\x7fELF, so it was written to every card and could never
    have started, and the entry that replaced ClassicWB's own working 68k
    4.16 with it made the card worse than leaving it alone.

    Nothing on Aminet carries a 68k build of Opus 4: what is there is the
    MorphOS port, the GPL source, catalogs and the manual. So the package is
    gone rather than pointed somewhere hopeful.
    """

    def test_directory_opus_is_not_offered(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        self.assertNotIn("diropus4", packages.CATALOGUE_BY_KEY)

    def test_no_elf_binary_reaches_the_card(self):
        #  Archives ship OS4, MorphOS and AROS builds beside the 68k one -
        #  iGame carries iGame.OS4 and iGame.MOS - so the question is not
        #  whether one is in the archive but whether it lands. Every one
        #  found among the files a package installs must be refused by the
        #  compatibility pass.
        from pistorm_imager.core import compat, packages          # noqa: PLC0415
        from pistorm_imager.core.util import Progress             # noqa: PLC0415
        cache = packages.cache_dir()
        fixer = compat.Compatibility(Progress())
        checked = elves = 0
        for package in packages.CATALOGUE:
            url = getattr(package.download, "url", "") or ""
            stem = Path(url).name
            for suffix in (".lha", ".zip", ".run", ".tar.gz"):
                stem = stem.removesuffix(suffix)
            if not stem or not (cache / f"{stem}.unpacked").is_dir():
                continue                    # not fetched on this machine
            for source, dest in packages.overlays_for([package.key],
                                                      progress=Progress()):
                path = Path(source)
                files = ([path] if path.is_file()
                         else [c for c in path.rglob("*") if c.is_file()])
                for item in files:
                    try:
                        data = item.read_bytes()
                    except OSError:
                        continue
                    checked += 1
                    if data[:4] != b"\x7fELF":
                        continue
                    elves += 1
                    landed = f"{dest}/{item.name}"
                    fixer.offer(landed, data)
                    with self.subTest(package=package.key, file=item.name):
                        self.assertTrue(
                            fixer.skip(landed),
                            f"{package.key} would put {item.name} on the card "
                            f"and AmigaOS 3.1 cannot load an ELF binary")
        if not checked:
            self.skipTest("no package archives are cached on this machine")
        self.assertTrue(elves, "no ELF binary was met, so nothing was proved")

    def test_a_68k_binary_is_left_alone(self):
        from pistorm_imager.core import compat                    # noqa: PLC0415
        fixer = compat.Compatibility(Progress())
        hunk = b"\x00\x00\x03\xf3 a real Amiga executable"
        fixer.offer("C/Thing", hunk)
        self.assertFalse(fixer.skip("C/Thing"))


class EachContentDriveGetsItsOwnLauncher(unittest.TestCase):
    """Games and demos are not the same thing and do not share a window.

    One iGame with one collections.prefs covering every drive put four hundred
    games and a few hundred demos in the same list, which is not what either
    is for. Each content drive gets its own installation instead, the way
    PiMiga does it - the first keeps the familiar name, and a Demos drive
    arrives as iDemos beside it.
    """

    def setUp(self):
        from pistorm_imager.core import builder                  # noqa: PLC0415
        self.builder = builder
        self.folder = Path(tempfile.mkdtemp(prefix="pistorm-launcher-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def _config(self, drives, keys=("igame",)):
        specs = [self.builder.AmigaPartitionSpec(name="DH0", bootable=True,
                                                 volume_name="System")]
        for index, (volume, whdload) in enumerate(drives, start=1):
            where = self.folder / volume
            (where / "WHDLoad").mkdir(parents=True) if whdload else where.mkdir()
            specs.append(self.builder.AmigaPartitionSpec(
                name=f"DH{index}", volume_name=volume,
                content_folder=str(where)))
        return self.builder.BuildConfig(target="/tmp/x", package_keys=list(keys),
                                        amiga_partitions=specs)

    def _instances(self, config, pairs=()):
        return self.builder._igame_instances(
            config, Progress(), list(pairs),
            packages.CATALOGUE_BY_KEY["igame"])

    def test_a_second_drive_gets_a_launcher_of_its_own(self):
        made = self._instances(self._config([("Games", True), ("Demos", True)]),
                               [("/tmp/tree", "Programs/iGame")])
        where = {dest for _src, dest in made}
        self.assertEqual(where, {"Programs/iGame", "Programs/iDemos"})

    def test_each_scans_only_its_own_drive(self):
        made = self._instances(self._config([("Games", True), ("Demos", True)]))
        scans = {dest: Path(src).read_text().split()[1]
                 for src, dest in made if src.endswith("collections.prefs")}
        self.assertEqual(scans["Programs/iGame"], "Games:WHDLoad")
        self.assertEqual(scans["Programs/iDemos"], "Demos:WHDLoad")

    def test_the_second_installation_is_the_whole_program(self):
        #  A collections.prefs on its own is a launcher with nothing to launch it.
        pairs = [("/tmp/iGame-v3.0.0", "Programs/iGame"),
                 ("/tmp/iGame", "Programs/iGame")]
        made = self._instances(self._config([("Games", True), ("Demos", True)]),
                               pairs)
        copied = [src for src, dest in made if dest == "Programs/iDemos"]
        self.assertEqual(len(copied), len(pairs) + 1,
                         f"the program itself was not copied: {copied}")

    def test_one_drive_still_gets_just_iGame(self):
        made = self._instances(self._config([("Games", True)]),
                               [("/tmp/tree", "Programs/iGame")])
        self.assertEqual({dest for _src, dest in made}, {"Programs/iGame"})

    def test_a_drawer_that_is_not_there_is_not_named(self):
        #  Pointing a launcher at a WHDLoad drawer that does not exist is how
        #  a donor's own list behaved.
        made = self._instances(self._config([("Music", False)]))
        text = next(Path(src).read_text().split()[1] for src, _d in made)
        self.assertEqual(text, "Music:")

    def test_nothing_is_made_without_the_package(self):
        self.assertEqual(self._instances(
            self._config([("Games", True)], keys=("whdload",))), [])

    def test_the_names_come_from_the_partitions(self):
        #  Not from anything written down here: a drive the user calls
        #  Cracktros gets iCracktros.
        made = self._instances(
            self._config([("Games", True), ("Cracktros", True)]),
            [("/tmp/tree", "Programs/iGame")])
        self.assertIn("Programs/iCracktros", {dest for _src, dest in made})


class NoPackageIsNamedInTheLogic(unittest.TestCase):
    """The catalogue decides what a package does; no code names one.

    A package key written into a branch is a rule that only ever applies to
    the one package somebody thought of.  Every such branch here turned out
    to be a rule about a *kind* of package - one that patches a library
    before Workbench starts, one that scans a drive of content, the one an
    RTG screen cannot do without - and each is now a field on the package.
    This is the guard that keeps it that way.
    """

    #  Words that are catalogue keys by coincidence, with what they really
    #  are.  Each one is a name in some other namespace entirely.
    ALLOWED = {
        ("pistorm_imager/cli.py", "identify"):
            "the identify subcommand, which reads Kickstart ROMs",
        ("pistorm_imager/core/compat.py", "picasso96"):
            "the Libs/Picasso96 drawer on the drive being read",
        ("pistorm_imager/core/content.py", "mui"):
            "the MUI: assign, in a list of AmigaDOS device names",
        ("pistorm_imager/core/packages.py", "lha"):
            "the lha command line unpacker, run on this machine",
        ("pistorm_imager/core/packages.py", "installer"):
            "Commodore's Installer command, as an icon's DefaultTool names it",
        ("pistorm_imager/core/builder.py", "whdload"):
            "the drawer a game collection keeps its installs in",
    }

    def test_no_source_file_names_a_package(self):
        import ast                                            # noqa: PLC0415
        root = Path(packages.__file__).parent.parent
        keys = {p.key for p in packages.CATALOGUE}

        #  Where the catalogue is defined is the one place keys belong.
        source = Path(packages.__file__).read_text().split("\n")
        first = next(i for i, line in enumerate(source)
                     if line.startswith("CATALOGUE: list"))
        last = next(i for i in range(first, len(source)) if source[i] == "]")

        named = []
        for path in sorted(root.rglob("*.py")):
            text = path.read_text()
            for node in ast.walk(ast.parse(text)):
                if not (isinstance(node, ast.Constant) and node.value in keys):
                    continue
                if path.name == "packages.py" and first < node.lineno <= last + 1:
                    continue
                where = str(path.relative_to(root.parent))
                if (where, node.value) in self.ALLOWED:
                    continue
                named.append(f"{where}:{node.lineno} names {node.value!r}: "
                             f"{text.splitlines()[node.lineno - 1].strip()}")
        self.assertEqual(named, [], "\n".join(
            ["a package is named in the logic; give it a field instead"]
            + named))


class OneAnswerToWhatACardShouldCarry(unittest.TestCase):
    """The tick boxes and the suggestion cannot disagree.

    They used to.  ``suggested()`` held a hand-written list of keys while the
    packages page ticked whatever had ``default=True``, and the two had
    drifted apart by nine packages in both directions: a fresh window ticked
    DefIcons and FreeWheel, which the suggestion never offered, and the
    suggestion offered iGame, the icon library, MagicMenu, VisualPrefs,
    FBlit, FText, FullPalette, Picasso96 and Scalos, which the window never
    ticked.  Both claimed to be "a sensible card".
    """

    def suggestion(self, machine="a1200", display=machines.Display.NATIVE,
                   **kw):
        return packages.suggested(machines.MACHINES_BY_KEY[machine],
                                  display, **kw)

    def test_everything_suggested_is_declared_recommended(self):
        for key in self.suggestion():
            with self.subTest(key):
                self.assertTrue(packages.CATALOGUE_BY_KEY[key].default)

    def test_everything_recommended_that_suits_is_suggested(self):
        machine = machines.MACHINES_BY_KEY["a1200"]
        got = set(self.suggestion(networking=True))
        for package in packages.CATALOGUE:
            if not package.default or package.support_only:
                continue
            if not package.suits(machine.chipset, machines.Display.NATIVE):
                continue
            #  Unless it clashes with one already in the set: the user is
            #  told about that when they choose it, not handed it.
            if package.clash_reasons(packages.expand(sorted(got))):
                continue
            with self.subTest(package.key):
                self.assertIn(package.key, got)

    def test_the_chipset_patches_stay_off_a_machine_with_no_chipset(self):
        #  A bare Pi has no blitter to patch and no palette to lock.
        bare = self.suggestion("raspi")
        for key in ("fblit", "ftext", "fullpalette"):
            self.assertNotIn(key, bare, key)

    def test_the_network_is_only_suggested_when_it_was_asked_for(self):
        without = set(self.suggestion())
        withit = set(self.suggestion(networking=True))
        network = {p.key for p in packages.in_category(packages.Category.NETWORK)}
        self.assertEqual(without & network, set())
        self.assertTrue(withit & network)

    def test_the_extras_in_the_network_group_stay_off(self):
        #  Getting online is the suggestion; an FTP client and an IRC client
        #  are a preference.
        withit = set(self.suggestion(networking=True))
        self.assertNotIn("amftp", withit)
        self.assertNotIn("wookiechat", withit)

    def test_the_cpu_patches_are_never_suggested(self):
        for display in machines.Display:
            for machine in machines.MACHINES:
                self.assertNotIn(
                    "mmulib",
                    packages.suggested(machine, display, networking=True))


class TheVirusKillerBringsItsScanner(unittest.TestCase):
    """VirusZ III is a front end; the recognition lives in xvs.library.

    Installing the program alone gives a virus killer that knows about no
    viruses at all, and it opens its file requester through reqtools.library,
    which a card must not assume the source drive happened to carry.
    """

    def test_the_scanner_and_the_requester_come_with_it(self):
        self.assertEqual(packages.expand(["virusz"]),
                         ["xvs", "reqtools", "virusz"])

    def test_the_scanner_is_the_part_that_has_to_be_current(self):
        note = packages.CATALOGUE_BY_KEY["xvs"].note
        self.assertIn("2025", note, "say how recent the scanner is")

    def test_neither_library_is_offered_on_its_own(self):
        #  Nobody chooses a library; they go away with the last thing that
        #  needed them.
        for key in ("xvs", "reqtools"):
            self.assertTrue(packages.CATALOGUE_BY_KEY[key].support_only, key)

    def test_it_lands_where_it_can_be_clicked(self):
        items = dict(packages.CATALOGUE_BY_KEY["virusz"].download.items)
        self.assertEqual(items["VirusZ/VirusZ"], "Utilities/VirusZ")
        self.assertIn("VirusZ/VirusZ.info", items,
                      "the program needs its own icon to be startable")
        self.assertEqual(items["VirusZ.info"], "Utilities",
                         "the drawer needs an icon or it cannot be opened")

    def test_it_does_not_run_at_boot(self):
        #  A resident memory watcher on a machine with 8 MB of fast RAM is a
        #  cost paid every second for a card that is written once.
        self.assertEqual(packages.CATALOGUE_BY_KEY["virusz"].startup, ())


class ACardThatStoppedAnsweringSaysSo(unittest.TestCase):
    """"Input/output error" is not an answer anybody can act on.

    Writing to a card failed with a bare errno, an hour into a build, and
    nothing said whether the fault was the card, the reader or this program.
    It was the card: the kernel had logged ``mmcblk0: recovery failed!`` 554
    times in three days and ``card ... removed`` fifteen, and sector 0 could
    not be read at all.  None of that reached the person watching the log.
    """

    def card(self, path="/dev/mmcblk0", size=63864569856):
        from pistorm_imager.core import devices                # noqa: PLC0415
        return devices.Device(path=path, name=Path(path).name, size=size,
                              model="SD64G", vendor="", transport="",
                              removable=True, hotplug=True, read_only=False,
                              partitions=[])

    def test_a_card_that_reads_is_allowed_through(self):
        from pistorm_imager.core import devices                # noqa: PLC0415
        with tempfile.NamedTemporaryFile(suffix=".img") as handle:
            handle.write(b"\0" * (256 * 1024))
            handle.flush()
            said = []
            devices.check_responds(self.card(handle.name, 256 * 1024), said.append)
        self.assertTrue(any("answers" in line for line in said), said)

    def test_a_card_that_has_gone_away_is_named_as_the_cause(self):
        from pistorm_imager.core import devices                # noqa: PLC0415
        import errno as errno_mod                              # noqa: PLC0415

        def refuse(*_a, **_kw):
            raise OSError(errno_mod.EIO, "Input/output error")

        with unittest.mock.patch("builtins.open", refuse):
            with self.assertRaises(RuntimeError) as caught:
                devices.check_responds(self.card())
        said = str(caught.exception)
        self.assertIn("stopped answering", said)
        self.assertIn("card or the reader, not the card image", said)
        self.assertIn("USB card reader", said,
                      "say what to actually try next")

    def test_not_being_allowed_to_look_is_not_a_verdict(self):
        #  The probe runs unprivileged too, where it can prove nothing.  A
        #  permission error must not be reported as a broken card.
        from pistorm_imager.core import devices                # noqa: PLC0415

        def refuse(*_a, **_kw):
            raise PermissionError(13, "Permission denied")

        said = []
        with unittest.mock.patch("builtins.open", refuse):
            devices.check_responds(self.card(), said.append)   # must not raise
        self.assertTrue(any("without privileges" in line for line in said), said)

    def test_a_dropout_mid_build_is_explained_not_just_raised(self):
        from pistorm_imager.core import builder, devices       # noqa: PLC0415
        import errno as errno_mod                              # noqa: PLC0415
        config = builder.BuildConfig(target="/dev/mmcblk0", target_is_device=True)

        def drop(*_a, **_kw):
            raise OSError(errno_mod.EIO, "Input/output error")

        with unittest.mock.patch.object(builder, "_run_build", drop):
            with self.assertRaises(RuntimeError) as caught:
                builder.run_build(config, Progress())
        self.assertIn("stopped answering", str(caught.exception))

    def test_a_real_fault_is_not_disguised_as_a_dead_card(self):
        #  Only the errnos that mean the card left the bus.  A bug of ours
        #  must still look like a bug of ours.
        from pistorm_imager.core import builder                # noqa: PLC0415
        config = builder.BuildConfig(target="/dev/mmcblk0", target_is_device=True)

        def bug(*_a, **_kw):
            raise OSError(2, "No such file or directory")

        with unittest.mock.patch.object(builder, "_run_build", bug):
            with self.assertRaises(OSError) as caught:
                builder.run_build(config, Progress())
        self.assertNotIsInstance(caught.exception, RuntimeError)

    def test_an_image_file_is_never_blamed_on_a_card(self):
        from pistorm_imager.core import builder                # noqa: PLC0415
        import errno as errno_mod                              # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/card.img", target_is_device=False)

        def drop(*_a, **_kw):
            raise OSError(errno_mod.EIO, "Input/output error")

        with unittest.mock.patch.object(builder, "_run_build", drop):
            with self.assertRaises(OSError) as caught:
                builder.run_build(config, Progress())
        self.assertNotIn("card or the reader", str(caught.exception))


class TheNewerCopyWinsWhoeverCarriesIt(unittest.TestCase):
    """Two packages carrying one file must not be settled by catalogue order.

    NewInstaller bundles ``identify.library`` and is listed before the
    identify package, so the first to write it won and the second was skipped
    with a single line - "already present, left as it is" - in an hour-long
    log. Every card came out with NewInstaller's copy while the library the
    user had ticked was silently left out.
    """

    def library(self, name, version, revision):
        """A stand-in carrying the ID string a real library carries."""
        return (b"\x00\x00\x03\xf3" + b"\0" * 32
                + f"{name} {version}.{revision} (1.1.2020)".encode() + b"\0")

    def test_a_library_states_its_version_without_a_ver_cookie(self):
        #  Libraries carry it in the resident tag, not in $VER:, and asking
        #  only for the cookie read every one of them as "no version".
        self.assertEqual(
            content.version_of(self.library("identify.library", 45, 1)),
            (45, 1))
        self.assertIsNone(content.version_of(b"identify 45.1 nothing here"),
                          "prose must not read as a version")

    def settle(self, files, as_trees=()):
        """Lay out (package, destination, name, bytes) and settle the clash.

        A package named in ``as_trees`` carries its file inside a drawer that
        is merged, which is how NewInstaller carries the libraries it bundles.
        Everything else names the file for itself, as its own ``items`` entry.
        """
        from pistorm_imager.core import builder, compat        # noqa: PLC0415
        root = Path(tempfile.mkdtemp(prefix="pistorm-clash-"))
        self.addCleanup(shutil.rmtree, root, True)
        overlays, credit, where = [], {}, {}
        for index, (who, destination, name, data) in enumerate(files):
            home = root / f"{index}-{who}"
            if who in as_trees:
                (home / "Libs").mkdir(parents=True)
                (home / "Libs" / name).write_bytes(data)
                pair = (str(home / "Libs"), destination)
            else:
                home.mkdir()
                (home / name).write_bytes(data)
                pair = (str(home / name), destination)
            overlays.append(pair)
            credit[pair] = who
            where[who] = pair
        fixer = compat.Compatibility(Progress())
        beaten = builder._settle_clashes(overlays, credit, fixer, Progress())
        return fixer, beaten, where

    THE_CLASH = [
        ("newinstaller", "Libs", "identify.library", None),
        ("identify", "Libs", "identify.library", None),
    ]

    def the_clash(self, order=("newinstaller", "identify")):
        """NewInstaller's bundled 12.3 against the identify package's 45.1."""
        versions = {"newinstaller": (12, 3), "identify": (45, 1)}
        return self.settle(
            [(who, "Libs", "identify.library",
              self.library("identify.library", *versions[who]))
             for who in order],
            as_trees=("newinstaller",))

    def test_the_newer_library_wins_whichever_package_is_listed_first(self):
        for order in (("newinstaller", "identify"),
                      ("identify", "newinstaller")):
            with self.subTest(order=order):
                fixer, beaten, where = self.the_clash(order)
                self.assertTrue(fixer.skip("Libs/identify.library"),
                                "the bundled copy is refused")
                self.assertNotIn(where["identify"], beaten)

    def test_the_winner_is_not_refused_along_with_the_loser(self):
        #  Refusing by path alone refused the chosen copy too, and the file
        #  landed nowhere at all - which a trial build caught and the unit
        #  tests had not.
        fixer, _beaten, _where = self.the_clash()
        self.assertFalse(
            fixer.skip("Libs/identify.library", named=True),
            "a file the package names for itself must still be written")

    def test_two_packages_that_both_name_it_drop_the_older(self):
        #  Neither is buried in a tree, so the loser goes from the list
        #  rather than being refused by path.
        fixer, beaten, where = self.settle([
            ("old", "Libs", "shared.library", self.library("shared.library", 1, 0)),
            ("new", "Libs", "shared.library", self.library("shared.library", 9, 9)),
        ])
        self.assertEqual(beaten, {where["old"]})
        self.assertFalse(fixer.skip("Libs/shared.library", named=True))

    def test_one_package_on_its_own_is_left_alone(self):
        #  A package that writes a file twice - a renamed binary beside the
        #  archive's own - is not a clash, and refusing either would take the
        #  file off the card entirely.
        fixer, beaten, _where = self.settle([
            ("igame", "Programs/iGame", "iGame",
             self.library("iGame.library", 2, 6)),
        ])
        self.assertFalse(fixer.skip("Programs/iGame/iGame"))
        self.assertEqual(beaten, set())

    def test_files_that_do_not_collide_are_untouched(self):
        fixer, beaten, _where = self.settle([
            ("a", "Libs", "one.library", self.library("one.library", 1, 0)),
            ("b", "Libs", "two.library", self.library("two.library", 1, 0)),
        ])
        self.assertFalse(fixer.skip("Libs/one.library"))
        self.assertFalse(fixer.skip("Libs/two.library"))
        self.assertEqual(beaten, set())

    def test_the_refusal_survives_the_switch_that_ends_displacing(self):
        #  Both packages write during the overlay pass, after displacing has
        #  been turned off. A rule stored in the displaced set would be gone
        #  by then, which is why this is a set of its own.
        fixer, _beaten, _where = self.the_clash()
        fixer.stop_displacing()
        self.assertTrue(fixer.skip("Libs/identify.library"))

    def test_nothing_is_refused_when_no_one_claims_it_by_name(self):
        #  Two bundles carrying the same file and neither installing it under
        #  its own name: refusing by path would refuse both, so this leaves
        #  the old behaviour rather than losing the file.
        fixer, beaten, _where = self.settle([
            ("one", "Libs", "shared.library", self.library("shared.library", 1, 0)),
            ("two", "Libs", "shared.library", self.library("shared.library", 9, 9)),
        ], as_trees=("one", "two"))
        self.assertFalse(fixer.skip("Libs/shared.library"))
        self.assertEqual(beaten, set())

    def test_the_catalogue_asks_for_the_release_that_is_maintained(self):
        #  Aminet still carries the 1997 upload under the shorter name.
        download = packages.CATALOGUE_BY_KEY["identify"].download
        self.assertIn("IdentifyUsr", download.path,
                      "Identify.lha is version 8.2 from 1997")


class AWarningThatIsWrongTeachesPeopleToIgnoreWarnings(unittest.TestCase):
    """Only warn that an archive is missing when it is actually missing.

    The check asked whether a package *can* be fetched and never whether it
    already had been, so a build whose cache held Roadshow opened its log
    with "roadshow cannot be downloaded here ... or it will be left out" and
    then installed it fifteen lines later.
    """

    def concerns(self, cached):
        from pistorm_imager.core import builder, packages   # noqa: PLC0415
        home = Path(tempfile.mkdtemp(prefix="pistorm-cache-"))
        self.addCleanup(shutil.rmtree, home, True)
        if cached:
            name = packages.CATALOGUE_BY_KEY["roadshow"].download.filename
            (home / name).write_bytes(b"not really an archive, but present")
        self.home = home
        with unittest.mock.patch.object(packages, "cache_dir",
                                        lambda: home):
            config = builder.BuildConfig(target="/tmp/card.img",
                                         package_keys=["roadshow"])
            return [c for c in config.concerns() if "browser" in c]

    def test_nothing_is_said_when_the_archive_is_already_there(self):
        self.assertEqual(self.concerns(cached=True), [])

    def test_it_is_still_said_when_the_archive_is_missing(self):
        said = self.concerns(cached=False)
        self.assertEqual(len(said), 1)

    def test_it_says_the_name_a_person_would_recognise(self):
        #  It printed the catalogue key - "roadshow" - which is not what the
        #  package is called anywhere the user can see.
        said = self.concerns(cached=False)[0]
        label = packages.CATALOGUE_BY_KEY["roadshow"].label
        self.assertIn(label, said)

    def test_and_where_to_put_it(self):
        #  The folder itself, not just the fact that a cache exists: it said
        #  "put the archive in the cache first" and never where that was.
        said = self.concerns(cached=False)[0]
        self.assertIn(str(self.home), said)


class ThePrivilegedBuildUsesYourCacheNotRootsq(unittest.TestCase):
    """Writing to a card must produce the same card as writing to a file.

    A direct card write runs the build under ``pkexec``, so it runs as root
    and ``Path.home()`` becomes ``/root``. Every archive the user had was
    invisible: packages were downloaded again into root's cache, and Roadshow
    - which its publisher serves only to a browser, so it can never be
    downloaded - was left off the card entirely. The same choices produced a
    different card depending on where it was being written.
    """

    def setUp(self):
        from pistorm_imager.core import emu68                # noqa: PLC0415
        self.emu68 = emu68
        self.addCleanup(setattr, emu68, "_CACHE", None)

    def test_the_cache_travels_in_the_job_file(self):
        from pistorm_imager.core import builder, jobs         # noqa: PLC0415
        home = Path(tempfile.mkdtemp(prefix="pistorm-job-"))
        self.addCleanup(shutil.rmtree, home, True)
        config = builder.BuildConfig(target="/dev/sdz", target_is_device=True,
                                     cache_root=str(home))
        jobs.save(config, home / "job.json")
        self.assertEqual(jobs.load(home / "job.json").cache_root, str(home))

    def test_it_is_used_even_when_home_says_otherwise(self):
        from pistorm_imager.core import packages              # noqa: PLC0415
        mine = Path(tempfile.mkdtemp(prefix="pistorm-mine-"))
        self.addCleanup(shutil.rmtree, mine, True)
        roots = Path(tempfile.mkdtemp(prefix="pistorm-root-"))
        self.addCleanup(shutil.rmtree, roots, True)
        with unittest.mock.patch.object(Path, "home", lambda: roots), \
                unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_CACHE_HOME", None)
            self.assertNotEqual(packages.cache_dir(), mine / "packages")
            self.emu68.use_cache(mine)
            self.assertEqual(packages.cache_dir(), mine / "packages")

    def test_a_path_that_is_not_there_is_ignored(self):
        #  A saved setup carried to another machine must fall back to that
        #  machine's cache rather than obey a directory that does not exist.
        from pistorm_imager.core import packages              # noqa: PLC0415
        self.emu68.use_cache("/nowhere/at/all")
        self.assertTrue(packages.cache_dir().is_dir())

    def test_the_build_applies_what_the_job_carried(self):
        from pistorm_imager.core import builder, packages     # noqa: PLC0415
        mine = Path(tempfile.mkdtemp(prefix="pistorm-applied-"))
        self.addCleanup(shutil.rmtree, mine, True)
        config = builder.BuildConfig(target="/tmp/card.img",
                                     cache_root=str(mine))

        def stop(*_a, **_kw):
            raise RuntimeError("far enough")

        with unittest.mock.patch.object(builder.BuildConfig, "validate", stop):
            with self.assertRaises(RuntimeError):
                builder._run_build(config, Progress())
        self.assertEqual(packages.cache_dir(), mine / "packages",
                         "the cache has to be set before anything is fetched")


class TheLauncherIsInstalledWithTheProgram(unittest.TestCase):
    """An installed copy has to have an icon and a menu entry.

    ``pipx install`` - installing from a published tag, which is how this is
    meant to be installed - puts the Python package in a virtual environment
    and nothing anywhere else. The desktop entry and the icon were in the
    repository, and the documented way to install them was a pair of
    ``install -Dm644`` lines run from a checkout, which is exactly what
    somebody installing from a tag does not have. So the application showed up
    as a generic drive in the desktop's grid, if at all.
    """

    def setUp(self):
        from pistorm_imager import desktopentry                # noqa: PLC0415
        self.desktopentry = desktopentry

    def test_both_files_travel_inside_the_package(self):
        #  Beside the package is not good enough: site-packages holds the
        #  package and nothing else.
        import pistorm_imager                                  # noqa: PLC0415
        data = Path(pistorm_imager.__file__).parent / "data"
        self.assertTrue(
            (data / "applications" / "pistorm-imager.desktop").is_file())
        self.assertTrue(
            (data / "icons" / "hicolor" / "scalable" / "apps"
             / "pistorm-imager.svg").is_file())

    def test_the_wheel_declares_them_as_package_data(self):
        #  Being in the source tree is not being in the wheel.
        text = Path(__file__).resolve().parent.parent.joinpath(
            "pyproject.toml").read_text()
        self.assertIn("[tool.setuptools.package-data]", text)
        self.assertIn(".desktop", text)
        self.assertIn(".svg", text)

    def test_it_installs_where_the_specification_says(self):
        root = Path(tempfile.mkdtemp(prefix="pistorm-xdg-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.desktopentry.install(root, log=lambda _t: None)
        entry = root / "applications" / "pistorm-imager.desktop"
        icon = root / "icons/hicolor/scalable/apps/pistorm-imager.svg"
        self.assertTrue(entry.is_file())
        self.assertTrue(icon.is_file())

    def test_the_entry_names_the_icon_that_is_installed(self):
        #  The name in Icon= has to be the icon's basename, or the desktop
        #  looks up something that is not there and falls back silently.
        root = Path(tempfile.mkdtemp(prefix="pistorm-xdg-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.desktopentry.install(root, log=lambda _t: None)
        entry = (root / "applications" / "pistorm-imager.desktop").read_text()
        named = [line.split("=", 1)[1].strip() for line in entry.splitlines()
                 if line.startswith("Icon=")]
        self.assertEqual(named, ["pistorm-imager"])
        self.assertTrue(
            (root / f"icons/hicolor/scalable/apps/{named[0]}.svg").is_file())

    def test_the_entry_runs_the_command_that_is_installed(self):
        #  Exec has to name the console script the packaging declares, or the
        #  menu entry is there and does nothing.
        entry = (self.desktopentry.SOURCE / "applications"
                 / "pistorm-imager.desktop").read_text()
        execs = [line.split("=", 1)[1].strip() for line in entry.splitlines()
                 if line.startswith("Exec=")]
        scripts = Path(__file__).resolve().parent.parent.joinpath(
            "pyproject.toml").read_text()
        self.assertEqual(len(execs), 1)
        self.assertIn(f'{execs[0]} = "pistorm_imager', scripts)

    def test_a_desktop_file_is_never_left_executable(self):
        #  Some file managers treat an executable .desktop as a script to run
        #  rather than an entry to read.
        root = Path(tempfile.mkdtemp(prefix="pistorm-xdg-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.desktopentry.install(root, log=lambda _t: None)
        mode = (root / "applications" / "pistorm-imager.desktop").stat().st_mode
        self.assertFalse(mode & 0o111)

    def test_installing_twice_is_not_an_error(self):
        #  It is the obvious thing to do after an upgrade.
        root = Path(tempfile.mkdtemp(prefix="pistorm-xdg-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.desktopentry.install(root, log=lambda _t: None)
        self.desktopentry.install(root, log=lambda _t: None)
        self.assertTrue(
            (root / "applications" / "pistorm-imager.desktop").is_file())



class ADisplayDriverBringsEveryLibraryItOpens(unittest.TestCase):
    """A monitor driver names the libraries it loads, and they have to be there.

    ``DEVS:Monitors/Picasso96`` is not a data file: it is an executable, and
    ``S:Startup-Sequence`` runs everything in that drawer at boot. Inside it is
    the string ``picasso96/rtg.library``, opened relative to ``LIBS:``.

    The catalogue installed the board driver, the settings, the API library and
    fastlayers - and not rtg.library, which is the RTG subsystem itself. So
    every card built with the Pi's HDMI as its screen asked at boot for a
    library that was not on it, said so on the console, and came up with no RTG
    screen modes at all. Only one of the three libraries the archive's own
    installer copies into ``SYS:Libs/Picasso96`` was being copied.

    The names are read out of the driver rather than written down here, so this
    holds for any display driver the catalogue gains later, and for the version
    of Picasso96 its publisher ships next.
    """

    #  "picasso96/rtg.library" and the like: a library opened through a drawer
    #  on the LIBS: path, which is how a graphics board's own pieces are found.
    OPENS = re.compile(rb"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+\.library)")

    MONITORS = "devs/monitors"

    def _unpacked(self, package):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        name = Path(getattr(package.download, "url", "") or "").name
        for suffix in (".lha", ".zip", ".run"):
            name = name.removesuffix(suffix)
        root = packages.cache_dir() / f"{name}.unpacked"
        return root if root.is_dir() else None

    def _drivers(self):
        """Every monitor driver the catalogue installs, with its archive."""
        from pistorm_imager.core import packages                 # noqa: PLC0415
        for package in packages.CATALOGUE:
            if package.download is None:
                continue
            root = self._unpacked(package)
            if root is None:
                continue
            for inside, destination in package.download.items:
                if destination.replace("\\", "/").lower() != self.MONITORS:
                    continue
                if inside.lower().endswith(".info"):
                    continue
                path = root / inside
                if path.is_file():
                    yield package, inside, path

    @staticmethod
    def _lands(package):
        """The paths on the card this package's files end up at, lowercased."""
        out = {f"{dest}/{Path(inside).name}".lower().lstrip("/")
               for inside, dest in package.download.items}
        out |= {f"{dest}/{new}".lower().lstrip("/")
                for _inside, dest, new in package.download.rename}
        out |= {f"{dest}/{new}".lower().lstrip("/")
                for _inside, dest, new, _tools in package.download.tooltypes}
        return out

    def test_every_library_a_monitor_driver_opens_is_installed(self):
        checked = 0
        for package, inside, path in self._drivers():
            landed = self._lands(package)
            for drawer, library in self.OPENS.findall(path.read_bytes()):
                wanted = (f"libs/{drawer.decode('latin-1')}/"
                          f"{library.decode('latin-1')}").lower()
                checked += 1
                with self.subTest(package=package.key, opens=wanted):
                    self.assertIn(
                        wanted, landed,
                        f"{package.label} installs {inside}, which opens "
                        f"{wanted} at boot, and does not install it")
        if not checked:
            self.skipTest("no package archives are unpacked on this machine")

    #  What a Picasso96 monitor opens to bring its subsystem up. A monitor
    #  driver that does this is an RTG board's, whatever it is called.
    RTG_MONITOR = b"picasso96/rtg.library"

    def _icon_for(self, package, monitor: str, root: Path):
        """The bytes of the icon this package installs for ``monitor``.

        Either an untouched copy out of the archive, or one this tool restamps
        on the way past - both are asked the same question, so the answer does
        not depend on which route the catalogue happens to use.
        """
        from pistorm_imager.core import amigainfo                # noqa: PLC0415
        wanted = f"{monitor}.info".lower()
        for inside, dest, new, entries in package.download.tooltypes:
            if f"{dest}/{new}".lower().endswith(wanted):
                data = (root / inside).read_bytes()
                for entry in entries:
                    key, _, value = entry.partition("=")
                    data = amigainfo.set_tooltype(data, key, value)
                return data
        for inside, dest in package.download.items:
            if f"{dest}/{Path(inside).name}".lower().endswith(wanted):
                return (root / inside).read_bytes()
        return None

    def test_an_rtg_monitor_is_told_which_board_to_drive(self):
        """The monitor icon has to name the card, or Picasso96 guesses.

        Picasso96 opens ``LIBS:Picasso96/<BOARDTYPE>.card``, and BOARDTYPE is a
        tool type on the monitor's icon in ``DEVS:Monitors``. The archive ships
        that icon with no tool types at all, because its own installer asks
        which board you have and writes one - so an untouched copy left
        Picasso96 with nothing to load.

        It does not fail quietly. It guesses, by scanning for an autoconfig
        board, and Emu68's VideoCore is not one - the card finds the Pi through
        its device tree. So every RTG card said
        "Could not create graphics board context for 'Picasso96'," at boot,
        left the console window open saying so, and Workbench then could not
        reset its screen because a window was open.
        """
        from pistorm_imager.core import amigainfo, compat        # noqa: PLC0415
        checked = 0
        for package, inside, path in self._drivers():
            if self.RTG_MONITOR not in path.read_bytes().lower():
                continue
            monitor = Path(inside).name
            icon = self._icon_for(package, monitor, self._unpacked(package))
            with self.subTest(package=package.key, monitor=monitor):
                self.assertIsNotNone(
                    icon, f"{package.label} installs an RTG monitor with no "
                          f"icon, so nothing can name its board")
                types = dict(
                    entry.split("=", 1) for entry in
                    amigainfo.read_tooltypes(icon) if "=" in entry)
                self.assertEqual(
                    types.get("BOARDTYPE"), compat.EMU68_BOARD,
                    f"{package.label}'s {monitor} icon must name the board "
                    f"this tool installs a card for")
            checked += 1
        if not checked:
            self.skipTest("no package archives are unpacked on this machine")


class StagedSoftwareCanBeStarted(unittest.TestCase):
    """A staged package must arrive with a way to start its installer.

    Several packages are copied onto the card rather than installed, because
    they patch the system and only their own Installer script can do that
    honestly. That bargain only works if the script can actually be run, and on
    Workbench a file with no ``.info`` beside it is not shown at all - so a
    staged installer with no icon is a package the card cannot install.

    Three separate faults produced that, and each is checked here:

    * ``_merged`` threw away every top-level ``.info``, which cost Roadshow the
      icon on ``Install_Roadshow``;
    * a package listing its files by hand could list the script and forget the
      icon, which is what happened to KingCON's ``Installation``;
    * and MCP, Scalos and Picasso96 ship the icon under a name of its own -
      ``MCP-Install.english.info`` saying ``SCRIPT=Install_MCP`` - so the icon
      has no file and the file has no icon, and Workbench draws neither.
    """

    def _pairs(self, package, root):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        return packages._icons_for(
            [(str(root / "Install_Thing"), "Storage/Install/Thing")])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_an_icon_travels_with_the_file_it_belongs_to(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        (self.root / "Install_Thing").write_text("script")
        (self.root / "Install_Thing.info").write_bytes(b"icon")
        extra = packages._icons_for(
            [(str(self.root / "Install_Thing"), "Storage/Install/Thing")])
        self.assertEqual(
            [(Path(s).name, d) for s, d in extra],
            [("Install_Thing.info", "Storage/Install/Thing")])

    def test_a_drawers_icon_goes_beside_it_not_inside_it(self):
        #  A drawer's icon lives in the drawer's *parent*. Placed inside, it is
        #  a file called Thing.info in a drawer nothing can see.
        from pistorm_imager.core import packages                 # noqa: PLC0415
        (self.root / "Thing").mkdir()
        (self.root / "Thing.info").write_bytes(b"icon")
        extra = packages._icons_for(
            [(str(self.root / "Thing"), "Programs/Thing")])
        self.assertEqual([(Path(s).name, d) for s, d in extra],
                         [("Thing.info", "Programs")])

    def test_an_icon_whose_file_is_left_out_stays_left_out(self):
        #  Nothing is invented and nothing is dragged along: an icon is only
        #  placed for something already being placed.
        from pistorm_imager.core import packages                 # noqa: PLC0415
        (self.root / "Install_Thing.info").write_bytes(b"icon")
        self.assertEqual(
            packages._icons_for([(str(self.root / "Other"), "Storage")]), [])

    @staticmethod
    def _icon(tooltypes):
        #  The same builder the compatibility tests use, so the two cannot
        #  drift into disagreeing about what an icon looks like.
        import struct                                            # noqa: PLC0415
        data = bytearray(78)
        struct.pack_into(">HH", data, 0, amigainfo.MAGIC, 1)
        struct.pack_into(">I", data, 54, 1)      # do_ToolTypes present
        block = bytearray(struct.pack(">I", (len(tooltypes) + 1) * 4))
        for entry in tooltypes:
            raw = entry.encode("latin-1") + b"\0"
            block += struct.pack(">I", len(raw)) + raw
        return bytes(data + block)

    def _orphan(self, script_name, icon_name, tooltypes):
        icon = self._icon(tooltypes)
        (self.root / script_name).write_text("; installer script")
        (self.root / icon_name).write_bytes(icon)
        return icon

    def test_a_script_is_given_the_icon_that_names_it(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        self._orphan("Install_Thing", "Thing-Install.english.info",
                     ["APPNAME=Thing", "LANGUAGE=english",
                      "SCRIPT=Install_Thing"])
        made = packages._named_icons(
            packages.CATALOGUE[0],
            [(str(self.root), "Storage/Install/Thing")], Progress())
        self.assertEqual([(Path(s).name, d) for s, d in made],
                         [("Install_Thing.info", "Storage/Install/Thing")])

    def test_the_english_installer_is_the_one_chosen(self):
        """An archive with one icon per language must not hand over a German one.

        MCP ships MCP-Install.deutsch.info and MCP-Install.english.info, alike
        but for the LANGUAGE tool type that Installer reads. Sorted order alone
        put deutsch first.
        """
        from pistorm_imager.core import amigainfo, packages      # noqa: PLC0415
        (self.root / "Install_Thing").write_text("; installer script")
        for language in ("deutsch", "english"):
            (self.root / f"Thing-Install.{language}.info").write_bytes(
                self._icon([f"LANGUAGE={language}", "SCRIPT=Install_Thing"]))
        made = packages._named_icons(
            packages.CATALOGUE[0],
            [(str(self.root), "Storage/Install/Thing")], Progress())
        self.assertEqual(len(made), 1, made)
        types = amigainfo.read_tooltypes(Path(made[0][0]).read_bytes())
        self.assertIn("LANGUAGE=english", types)

    def test_a_script_that_already_has_an_icon_is_left_alone(self):
        from pistorm_imager.core import packages                 # noqa: PLC0415
        self._orphan("Install_Thing", "Thing-Install.english.info",
                     ["SCRIPT=Install_Thing"])
        (self.root / "Install_Thing.info").write_bytes(b"its own icon")
        self.assertEqual(packages._named_icons(
            packages.CATALOGUE[0],
            [(str(self.root), "Storage/Install/Thing")], Progress()), [])


class TheIconRulesAreActuallyWiredIn(unittest.TestCase):
    """The rules above must run inside ``fetch``, not merely exist.

    Asserting that ``_icons_for`` returns an icon proves nothing about a card:
    the first version of these tests called the two helpers directly and went
    on passing with both of them unhooked from ``fetch``, which is the state
    that shipped the fault. So each route a package can take through ``fetch``
    is driven here with a real archive on disk.
    """

    def setUp(self):
        self.cache = Path(tempfile.mkdtemp(prefix="pistorm-icons-"))
        self.addCleanup(shutil.rmtree, self.cache, ignore_errors=True)
        patch = unittest.mock.patch.object(packages, "cache_dir",
                                           lambda: self.cache)
        patch.start()
        self.addCleanup(patch.stop)
        self.tree = self.cache / "Thing.unpacked"
        (self.tree / "Thing").mkdir(parents=True)
        unpack = unittest.mock.patch.object(
            packages, "unpack", lambda *_a, **_k: self.tree)
        unpack.start()
        self.addCleanup(unpack.stop)
        download = unittest.mock.patch.object(
            packages, "download_archive",
            lambda *_a, **_k: self.cache / "Thing.lha")
        download.start()
        self.addCleanup(download.stop)

    def _icon(self, tooltypes):
        import struct                                            # noqa: PLC0415
        data = bytearray(78)
        struct.pack_into(">HH", data, 0, amigainfo.MAGIC, 1)
        struct.pack_into(">I", data, 54, 1)
        block = bytearray(struct.pack(">I", (len(tooltypes) + 1) * 4))
        for entry in tooltypes:
            raw = entry.encode("latin-1") + b"\0"
            block += struct.pack(">I", len(raw)) + raw
        return bytes(data + block)

    def _package(self, **kw):
        return packages.Package("thing", "Thing", "a package",
                                download=packages.Download("x/y/Thing.lha", **kw))

    def _landed(self, package):
        return {f"{dest}/{Path(src).name}"
                for src, dest in packages.fetch(package, Progress())}

    def test_a_listed_script_arrives_with_its_icon(self):
        inner = self.tree / "Thing"
        (inner / "Installation").write_text("; script")
        (inner / "Installation.info").write_bytes(self._icon([]))
        landed = self._landed(self._package(
            items=(("Thing/Installation", "Storage/Install/Thing"),)))
        self.assertIn("Storage/Install/Thing/Installation.info", landed,
                      "the script landed with no way to start it")

    def test_a_staged_archive_keeps_the_icon_that_names_its_script(self):
        inner = self.tree / "Thing"
        (inner / "Install_Thing").write_text("; script")
        (inner / "Thing-Install.english.info").write_bytes(
            self._icon(["LANGUAGE=english", "SCRIPT=Install_Thing"]))
        landed = self._landed(self._package(stage="Storage/Install/Thing"))
        self.assertIn("Storage/Install/Thing/Install_Thing.info", landed,
                      "the installer cannot be started from Workbench")

    def test_a_merged_archive_keeps_its_top_level_icons(self):
        inner = self.tree / "Thing"
        (inner / "Install_Thing").write_text("; script")
        (inner / "Install_Thing.info").write_bytes(self._icon([]))
        (inner / "Libs").mkdir()
        (inner / "Libs" / "thing.library").write_bytes(b"lib")
        landed = self._landed(self._package(merge=True,
                                            stage="Storage/Install/Thing"))
        self.assertIn("Storage/Install/Thing/Install_Thing.info", landed,
                      "_merged dropped the icon off its own installer")


class WhatACardIsBetterOffWithout(unittest.TestCase):
    """Finding the clutter on a drive rather than being told what it is.

    A list of paths typed into the source - or into a saved job - is right for
    one distribution and finds nothing on the next. So each of these is a kind
    recognised from evidence in the files.
    """

    def _reader(self, files):
        """A volume made of the paths given, with drawers implied by them."""
        dirs = set()
        for path in files:
            parts = path.split("/")
            for depth in range(1, len(parts)):
                dirs.add("/".join(parts[:depth]))

        class Entry:
            def __init__(self, path, is_dir):
                self.path, self.name = path, path.rpartition("/")[2]
                self.is_dir = is_dir
                self.anode = self.block = abs(hash(path)) & 0xFFFFFF

        by_locator = {}

        def entry(path, is_dir):
            made = Entry(path, is_dir)
            by_locator[made.anode] = path
            return made

        class Reader:
            def listdir(self, where=None):
                parent = "" if where is None else by_locator.get(where, "\0")
                out = []
                for path in sorted(dirs | set(files)):
                    head, _, tail = path.rpartition("/")
                    if head == parent and tail:
                        out.append(entry(path, path in dirs))
                return out

            def find(self, path):
                if path in dirs:
                    return entry(path, True)
                if path in files:
                    return entry(path, False)
                return None

            def read_file(self, e):
                return files.get(getattr(e, "path", ""), b"")
        return Reader()

    def kinds(self, found):
        return {c.path: c.kind for c in found}

    # ------------------------------------------------------------ empty

    def test_a_drawer_of_nothing_but_icons_is_empty(self):
        #  Icons are not files as far as anybody using the card is concerned.
        found = content.clutter(self._reader({"Spare/thing.info": b"icon"}))
        self.assertEqual(self.kinds(found), {"Spare": content.EMPTY})

    def test_a_scaffold_is_offered_but_not_assumed(self):
        """A-Z letter drawers around one title: offered, defaulting to keep."""
        #  A letter drawer holds an icon and nothing else, which is what makes
        #  it empty as far as anybody using the card is concerned.
        files = {f"Demos/{letter}/def_drawer.info": b"icon"
                 for letter in "ABCDEFGHIJ"}
        files["Demos/A/RealDemo/RealDemo.slave"] = b"x"
        found = [c for c in content.clutter(self._reader(files))
                 if c.path == "Demos"]
        self.assertEqual(len(found), 1, found)
        self.assertFalse(found[0].certain, "a judgement must be offered, not made")

    def test_a_full_drawer_is_left_alone(self):
        files = {f"Programs/Thing/file{n}": b"data" for n in range(6)}
        self.assertNotIn("Programs/Thing", self.kinds(content.clutter(
            self._reader(files))))

    def test_what_the_build_is_about_to_fill_is_never_offered(self):
        #  A drawer that is empty now is not empty on the finished card.
        found = content.clutter(self._reader({"Internet/x.info": b"i"}),
                                keep=["Internet"])
        self.assertEqual(found, [])

    # --------------------------------------------------------- emulator

    def test_a_drawer_of_emulator_scripts_is_found(self):
        """Recognised by what the files invoke, not by what they are called."""
        files = {"MyFiles/UAE/JIT": b"uae-configuration cpu_speed max\n",
                 "MyFiles/UAE/Blitter": b"uae-configuration blitter\n"}
        self.assertEqual(self.kinds(content.clutter(self._reader(files))),
                         {"MyFiles/UAE": content.EMULATOR})

    def test_a_drawer_holding_anything_real_is_not_emulator_only(self):
        files = {"Tools/Mixed/JIT": b"uae-configuration cpu_speed max\n",
                 "Tools/Mixed/Useful": b"Echo \"this one works anywhere\"\n"}
        #  The drawer stays; the one script in it that only an emulator can
        #  run is offered on its own.
        self.assertEqual(self.kinds(content.clutter(self._reader(files))),
                         {"Tools/Mixed/JIT": content.EMULATOR})

    def test_a_button_bar_is_read_though_it_is_not_plain_text(self):
        """A ButtonMenu bar is a binary record with its commands inside it.

        Rejecting anything holding a NUL byte, or anything under nine-tenths
        printable, threw away every one of these - which are exactly the files
        the emulator rule has to read.
        """
        files = {"MyFiles/Bars/UAEbar":
                 b"BM123\x00UAE\x00topaz.font\x00\x08\x00uae-configuration\x00"}
        self.assertEqual(self.kinds(content.clutter(self._reader(files))),
                         {"MyFiles/Bars": content.EMULATOR})

    def test_a_picture_is_not_read_as_a_script(self):
        #  A PNG read as latin-1 yields enough accidental text to be condemned.
        files = {"Art/Pics/Me.png": b"\x89PNG\r\n\x1a\n" + b"uae-configuration"}
        self.assertNotIn(content.EMULATOR,
                         self.kinds(content.clutter(self._reader(files))).values())

    # ----------------------------------------------------------- assigns

    def test_an_assign_broken_by_a_removal_is_reported(self):
        files = {"S/Assign-Startup": b"Assign >NIL: A-Games: SYS:Games\n",
                 "Games/AGame": b"x"}
        found = [c for c in content.clutter(self._reader(files),
                                            going=["Games"])
                 if c.kind == content.BROKEN]
        self.assertEqual(len(found), 1, found)
        self.assertIn("A-Games:", found[0].path)
        self.assertTrue(found[0].certain)

    def test_an_assign_that_still_resolves_is_left_alone(self):
        files = {"S/Assign-Startup": b"Assign >NIL: A-Games: SYS:Games\n",
                 "Games/AGame": b"x"}
        self.assertEqual([c for c in content.clutter(self._reader(files))
                          if c.kind == content.BROKEN], [])

    def test_a_bare_device_is_not_judged(self):
        """"Assign ENV: RAM:" names a device, not a drawer on this drive."""
        files = {"S/Startup-Sequence": b"C:Assign >NIL: ENV: RAM:\n"}
        self.assertEqual([c for c in content.clutter(self._reader(files))
                          if c.kind == content.BROKEN], [])

    def test_an_assign_behind_another_assign_is_not_guessed_at(self):
        files = {"S/User-Startup": b"Assign >NIL: HELP: LOCALE:Help\n"}
        self.assertEqual([c for c in content.clutter(self._reader(files))
                          if c.kind == content.BROKEN], [])


class AnEmptyDrawerTheInstallIsAboutToFill(unittest.TestCase):
    """Empty on the drive is not empty on the finished card.

    ClassicWB ships `Rexxc` and `Expansion` holding nothing at all, and the
    Workbench floppy install fills both. Offered as "empty" and ticked, the
    drawer was refused - and refusing a drawer refuses everything destined for
    it, so Commodore's ARexx commands had nowhere to land and a card came out
    with `System/Rexxmast` still started at boot and no `rx` to run anything.

    That reached a real card before this test existed.
    """

    def _reader(self, files):
        dirs = set()
        for path in files:
            parts = path.split("/")
            for depth in range(1, len(parts)):
                dirs.add("/".join(parts[:depth]))

        class Entry:
            def __init__(self, path, is_dir):
                self.path, self.name = path, path.rpartition("/")[2]
                self.is_dir = is_dir
                self.anode = self.block = abs(hash(path)) & 0xFFFFFF

        by_locator = {}

        def entry(path, is_dir):
            made = Entry(path, is_dir)
            by_locator[made.anode] = path
            return made

        class Reader:
            def listdir(self, where=None):
                parent = "" if where is None else by_locator.get(where, "\0")
                return [entry(p, p in dirs) for p in sorted(dirs | set(files))
                        if p.rpartition("/")[0] == parent and p.rpartition("/")[2]]

            def find(self, path):
                if path in dirs:
                    return entry(path, True)
                if path in files:
                    return entry(path, False)
                return None

            def read_file(self, e):
                return files.get(getattr(e, "path", ""), b"")
        return Reader()

    DRIVE = {"Rexxc/.keepme.info": b"icon", "Spare/.keepme.info": b"icon"}

    def test_a_drawer_the_floppies_fill_is_never_offered(self):
        found = {c.path for c in content.clutter(self._reader(self.DRIVE),
                                                 keep=["Rexxc"])}
        self.assertNotIn("Rexxc", found,
                         "offering this takes Commodore's ARexx commands with it")
        #  ...and the guard is not so broad that it saves everything.
        self.assertIn("Spare", found)

    def test_the_disks_say_which_drawers_those_are(self):
        """Read off the disks the user has, not from a list written here."""
        from pistorm_imager.core import amigaos                  # noqa: PLC0415
        folder = Path(__file__).resolve().parent.parent / "samples" / "workbench"
        if not folder.is_dir() or not any(folder.glob("*.adf")):
            self.skipTest("the Workbench disk images are not here")
        drawers = amigaos.drawers_on_the_disks(folder)
        self.assertIn("Rexxc", drawers)
        self.assertIn("Expansion", drawers)
        self.assertIn("Utilities", drawers)


class AnInstallerThatRewritesTheBootScript(unittest.TestCase):
    """ClassicWB's PeterK icon installer left a card unbootable.

    It replaces S:Startup-Sequence with a stub so it can swap libraries that
    are in use, reboots, does the work and restores the real script. When it
    does not finish, the stub is what boots: no IPrefs, no LoadWB, a grey
    screen for ever, and the only way back a Shell from the boot menu. That
    happened on a real card and on the emulator both.

    The build installs PeterK's icon.library itself now, with the soft-kick
    line before IPrefs, so that installer is a second and far riskier route to
    something already done.
    """

    def _reader(self, files):
        return WhatACardIsBetterOffWithout._reader(self, files)

    SUPPORT = (b"Copy SYS:S/Startup-Sequence Disable/S/ CLONE\n"
               b"Copy Install_Icons SYS:S/Startup-Sequence CLONE\n"
               b"Reset\n")

    def test_only_the_line_that_overwrites_is_matched(self):
        """The backup line names the same file and is harmless."""
        keep = "Copy SYS:S/Startup-Sequence Disable/S/ CLONE"
        kill = "Copy Install_Icons SYS:S/Startup-Sequence CLONE"
        self.assertFalse(content.REPLACES_THE_BOOT.search(keep),
                         "calling a backup dangerous condemns good scripts")
        self.assertTrue(content.REPLACES_THE_BOOT.search(kill))
        for harmless in ("Execute S:Startup-Sequence",
                         "IF EXISTS S:Startup-Sequence",
                         "; restores S:Startup-Sequence afterwards"):
            self.assertFalse(content.REPLACES_THE_BOOT.search(harmless),
                             harmless)

    def test_it_is_offered_on_when_we_already_install_what_it_provides(self):
        files = {"MyFiles/Install/Icons/Install_Icons_Support": self.SUPPORT,
                 "MyFiles/Install/Icons/Enable/Libs/icon.library": b"lib"}
        found = [c for c in content.clutter(self._reader(files),
                                            provided=["icon.library"])
                 if c.kind == content.RISK]
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].certain)
        self.assertIn("icon.library", found[0].reason)

    def test_it_is_only_offered_as_a_question_otherwise(self):
        files = {"MyFiles/Install/Icons/Install_Icons_Support": self.SUPPORT}
        found = [c for c in content.clutter(self._reader(files))
                 if c.kind == content.RISK]
        self.assertEqual(len(found), 1)
        self.assertFalse(found[0].certain,
                         "with nothing to replace it, removing it is a choice")

    def test_a_system_drawer_is_never_offered_however_it_is_found(self):
        """The one way this feature could destroy a card rather than tidy it.

        A script inside S: matched the rule and the whole S drawer was
        offered - every script on the card, Startup-Sequence included.
        """
        files = {"S/RADboot/RADboot": self.SUPPORT,
                 "C/something": self.SUPPORT,
                 "Libs/thing": self.SUPPORT}
        offered = {c.path for c in content.clutter(self._reader(files))}
        for drawer in ("S", "C", "Libs"):
            self.assertNotIn(drawer, offered, f"{drawer} must never be offered")


class BuildsForOtherProcessorsAreLeftBehind(unittest.TestCase):
    """One binary per processor: install the right one, drop the rest.

    An archive shipping iGame.030, iGame.040 and iGame.060 is installed by
    `rename` - the right one goes on under the name its icon launches - and its
    drawer is copied whole as well, so the others land beside it. A card for a
    68040 carried three copies in one drawer: two for hardware it has not got,
    one byte for byte identical to the iGame next to it, and not one of them
    with an icon to click.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def package(self, inside, newname):
        return packages.Package(
            "thing", "Thing", "a package",
            download=packages.Download("x/y/Thing.lha",
                                       rename=((inside, "Programs/Thing",
                                                newname),)))

    def test_the_others_are_refused_and_the_chosen_one_is_not(self):
        drawer = self.root / "Thing"
        drawer.mkdir()
        for name in ("Prog.030", "Prog.040", "Prog.060", "Prog.guide",
                     "ReadMe"):
            (drawer / name).write_text("x")
        got = packages.cpu_leftovers(
            self.package("Thing/Prog.040", "Prog"),
            [(str(drawer), "Programs/Thing")])
        self.assertEqual(
            sorted(got), ["Programs/Thing/Prog.030", "Programs/Thing/Prog.040",
                          "Programs/Thing/Prog.060"])
        #  The installed copy lands under its own name and is untouched; only
        #  the drawer's own leftovers are refused.
        self.assertNotIn("Programs/Thing/Prog", got)
        self.assertNotIn("Programs/Thing/ReadMe", got)
        self.assertNotIn("Programs/Thing/Prog.guide", got)

    def test_a_suffix_that_is_not_a_processor_is_left_alone(self):
        """AWeb.developer is a different build, not a different processor."""
        drawer = self.root / "Thing"
        drawer.mkdir()
        for name in ("AWeb", "AWeb.developer", "AWeb.040"):
            (drawer / name).write_text("x")
        got = packages.cpu_leftovers(
            self.package("Thing/AWeb.040", "AWeb"),
            [(str(drawer), "Programs/Thing")])
        self.assertIn("Programs/Thing/AWeb.040", got)
        self.assertNotIn("Programs/Thing/AWeb.developer", got)

    def test_a_package_that_renames_nothing_refuses_nothing(self):
        no_rename = packages.Package("thing", "Thing", "a package",
                                     download=packages.Download("x/y/T.lha"))
        self.assertEqual(packages.cpu_leftovers(no_rename, []), {})


class AnInstallerForSomethingAlreadyInstalled(unittest.TestCase):
    """An archive's own Installer script, where the build did the installing.

    Staged into Storage/Install, that script is the entire point - the package
    patches the system and only its own Installer can do it honestly. Installed
    by this tool instead, the same script sits in the finished drawer offering
    to do again what is already done: Programs/iGame/Install-iGame beside the
    iGame just installed, Programs/AWeb_APL/Install beside AWeb.

    Where it lands is the whole discriminator. iGame's, AWeb's and Picasso96's
    icons all say DefaultTool=Installer, so nothing about the file or the icon
    separates them - only whether it is going to the staging drawer.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.package = packages.Package("thing", "Thing", "a package",
                                        download=packages.Download("x/y/T.lha"))

    def drawer(self, tool="Installer"):
        import struct                                            # noqa: PLC0415
        made = self.root / "Thing"
        made.mkdir(exist_ok=True)
        (made / "Install-Thing").write_text("; installer script")
        (made / "Thing").write_bytes(b"\x00\x00\x03\xf3the program")
        data = bytearray(78)
        struct.pack_into(">HH", data, 0, amigainfo.MAGIC, 1)
        (made / "Install-Thing.info").write_bytes(
            amigainfo.set_default_tool(bytes(data), tool))
        return made

    def test_it_goes_when_the_build_installed_the_software(self):
        got = packages.redundant_installers(
            self.package, [(str(self.drawer()), "Programs/Thing")])
        self.assertEqual(sorted(got),
                         ["Programs/Thing/Install-Thing",
                          "Programs/Thing/Install-Thing.info"])
        #  The program itself is never refused.
        self.assertNotIn("Programs/Thing/Thing", got)

    def test_it_stays_when_the_package_is_staged(self):
        """Storage/Install is where an installer is the point of the drawer."""
        got = packages.redundant_installers(
            self.package,
            [(str(self.drawer()), f"{packages.STAGING}/Thing")])
        self.assertEqual(got, {})

    def test_a_script_that_is_not_an_installer_is_left_alone(self):
        got = packages.redundant_installers(
            self.package, [(str(self.drawer(tool="IconX")), "Programs/Thing")])
        self.assertEqual(got, {})

    def test_an_icon_with_no_file_beside_it_is_not_one(self):
        made = self.drawer()
        (made / "Install-Thing").unlink()
        self.assertEqual(packages.redundant_installers(
            self.package, [(str(made), "Programs/Thing")]), {})


class WhatTheRaspberryPiSideDecides(unittest.TestCase):
    """USB is the first thing on a card that depends on the Pi, not the Amiga.

    Everything else the imager installs cares about the chipset, the screen
    or the processor.  A USB host controller is on the Raspberry Pi, so three
    new questions decide whether the software is worth offering at all: which
    Pi is on the board, which Emu68 is booting it, and - as ever - what is
    executing 68k code.

    Each of those is a *refusal* rather than a preference, which is why they
    are tested here: a package offered where it cannot work is the failure
    this project guards against hardest, because the card then looks as
    though the choice was honoured.
    """

    def usb(self) -> packages.Package:
        """Whatever in the catalogue needs a USB socket, found not named."""
        found = [p for p in packages.CATALOGUE
                 if packages.USB_UNIT in " ".join(p.startup)]
        self.assertTrue(found)
        self.assertTrue(all(p.role == packages.ROLE_USB_STACK for p in found),
                        "only a USB stack asks which socket it is on")
        return found[0]

    def fits(self, **hardware) -> bool:
        settings = dict(pi=machines.Pi.PI4, cpu=machines.Cpu.M68040,
                        emu68_tag="v1.1.0-beta.1")
        settings.update(hardware)
        return self.usb().suits(machines.Chipset.OCS,
                                machines.Display.RTG_HDMI, **settings)

    def test_a_pi_with_an_xhci_controller_can_have_it(self):
        self.assertTrue(self.fits())
        self.assertTrue(self.fits(pi=machines.Pi.CM4))

    def test_a_pi_3_cannot(self):
        #  Its USB is a DWC OTG controller on the SoC, which nothing in this
        #  catalogue drives - so the software is refused rather than shipped
        #  to enumerate nothing.
        self.assertFalse(self.fits(pi=machines.Pi.PI3))

    def test_an_unanswered_question_is_not_permission(self):
        #  A caller that has not been told which Pi it is cannot honestly
        #  offer software that only works on some of them.
        self.assertFalse(self.fits(pi=None))

    def test_an_emu68_too_old_to_reach_the_controller_refuses_it(self):
        #  1.1 is what maps the PCIe window the controller lives behind.
        self.assertFalse(self.fits(emu68_tag="v1.0.7"))
        self.assertTrue(self.fits(emu68_tag="v1.1.0-alpha.1"))

    def test_a_version_nobody_can_read_is_allowed_through(self):
        #  A build from a local zip or an unpacked folder carries no tag. The
        #  alternative - refusing what cannot be checked - would hide the
        #  software from everybody building that way.
        self.assertTrue(self.fits(emu68_tag=""))
        self.assertTrue(self.fits(emu68_tag=None))

    def test_the_suggestion_never_offers_it_where_it_cannot_work(self):
        key = self.usb().key
        for machine in machines.MACHINES:
            for pi in machines.Pi:
                offered = packages.suggested(
                    machine, machines.Display.RTG_HDMI, pi=pi,
                    emu68_tag="v1.1.0-beta.1")
                if not pi.has_xhci:
                    self.assertNotIn(key, offered,
                                     f"{machine.key} with {pi.value}")

    def test_it_brings_the_driver_and_the_toolkit_with_it(self):
        #  The stack is half of a pair - it ships no host controller driver
        #  at all - and its control panel is a MUI application.
        needed = packages.expand([self.usb().key])
        self.assertIn(self.usb().key, needed)
        drivers = [key for key in needed
                   if any(destination.lower().startswith("devs/usbhardware")
                          for _inside, destination
                          in (packages.CATALOGUE_BY_KEY[key].download.items
                              if packages.CATALOGUE_BY_KEY[key].download
                              else ()))]
        self.assertTrue(drivers, f"nothing installs a host controller: {needed}")
        self.assertLess(needed.index(drivers[0]), needed.index(self.usb().key),
                        "the driver has to be on the card before the stack "
                        "that opens it")


class TheProcessorChoosesTheArchive(unittest.TestCase):
    """Some publishers build one archive per processor, not one holding three.

    The catalogue records all of them and the machine picks, rather than the
    URL for the one processor that can reach the software today being written
    in as though it were the package.  Everything that can reach these
    archives runs on Emu68, which is a 68040-class core, so that choice cannot
    be wrong today - but the rule is that the processor decides, and encoding
    only today's accident would lose it.
    """

    def per_cpu(self) -> list[packages.Package]:
        return [p for p in packages.CATALOGUE
                if p.download and p.download.per_cpu]

    def test_there_is_one_and_it_covers_the_processors_it_claims(self):
        for package in self.per_cpu():
            with self.subTest(package.key):
                for value, path in package.download.per_cpu:
                    machines.Cpu(value)          # raises if it is not one
                    chosen = package.archive(machines.Cpu(value))
                    self.assertTrue(chosen.url.startswith("http"), path)

    def test_a_pistorm_gets_the_build_emu68_can_run(self):
        for package in self.per_cpu():
            with self.subTest(package.key):
                chosen = package.archive(machines.PISTORM_CPU)
                self.assertEqual(chosen.path,
                                 dict(package.download.per_cpu)[
                                     machines.PISTORM_CPU.value])

    def test_each_processor_gets_its_own(self):
        for package in self.per_cpu():
            names = {cpu: package.archive(cpu).filename
                     for cpu, _path in
                     ((machines.Cpu(value), path)
                      for value, path in package.download.per_cpu)}
            #  One archive may serve several processors - XAD's 020 build is
            #  its author's answer for a 68020, 68030 and 68040 alike - but
            #  every archive named has to be one some processor gets.
            paths = {path.rsplit("/", 1)[-1]
                     for _value, path in package.download.per_cpu}
            with self.subTest(package.key):
                self.assertEqual(set(names.values()), paths, names)

    def test_a_processor_nobody_builds_for_falls_back_to_the_oldest(self):
        #  The oldest build is the one that runs anywhere, so an answer this
        #  does not have is the conservative one rather than no archive.
        for package in self.per_cpu():
            with self.subTest(package.key):
                self.assertEqual(package.archive(None).path,
                                 package.download.per_cpu[0][1])


class TheClockKeepsTheHostsTime(unittest.TestCase):
    """The time zone is this computer's, read off it rather than asked.

    UnZip's readme says that without TZ it treats archive times as local
    time, and AmiTimeKeeper takes only the offset from Locale without one -
    so a card that leaves it for the readme is an hour out half the year.
    """

    def zone_file(self, data: bytes) -> Path:
        folder = Path(tempfile.mkdtemp(prefix="pistorm-tz-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "localtime").write_bytes(data)
        return folder / "localtime"

    def test_the_rule_is_read_from_the_end_of_the_zone_file(self):
        path = self.zone_file(b"TZif2" + bytes(60) + b"\nGMT0BST,M3.5.0/1,M10.5.0\n")
        self.assertEqual(packages.host_time_zone(path),
                         "GMT0BST,M3.5.0/1,M10.5.0")

    def test_a_file_with_no_rule_gives_none(self):
        self.assertEqual(packages.host_time_zone(
            self.zone_file(b"TZif\0" + bytes(60))), "")
        self.assertEqual(packages.host_time_zone(
            self.zone_file(b"not a zone file\n")), "")
        self.assertEqual(packages.host_time_zone(Path("/nonexistent")), "")

    def test_the_settings_carry_it_and_go_without_it(self):
        known = packages.hardware_settings(None, "CET-1CEST,M3.5.0,M10.5.0/3")
        self.assertEqual(known[packages.TIME_ZONE],
                         "CET-1CEST,M3.5.0,M10.5.0/3")
        self.assertEqual(known[packages.TIME_ZONE_LINE],
                         "TZ=CET-1CEST,M3.5.0,M10.5.0/3\n")
        unknown = packages.hardware_settings(None, "")
        self.assertNotIn(packages.TIME_ZONE, unknown,
                         "ENVARC:TZ is left out rather than written empty")
        self.assertEqual(unknown[packages.TIME_ZONE_LINE], "",
                         "AmiTimeKeeper's settings are written without it")

    def test_both_programs_are_given_it(self):
        texts = {(w.destination, w.name): w.text
                 for key in ("unzip", "amitimekeeper")
                 for w in packages.CATALOGUE_BY_KEY[key].download.write}
        self.assertEqual(texts[("Prefs/Env-Archive", "TZ")],
                         "{" + packages.TIME_ZONE + "}")
        self.assertIn("{" + packages.TIME_ZONE_LINE + "}",
                      texts[("Prefs/Env-Archive/AmiTimeKeeper",
                             "timekeeper.prefs")])


class ScummVMKnowsItsGames(unittest.TestCase):
    """The freeware games ticked with ScummVM are in its launcher.

    Placed and not registered, they were on the card and ScummVM opened to
    an empty list until each drawer was found with Add Game.
    """

    def ini(self, text: str = "[scummvm]\nsavepath=PROGDIR:saves/\n") -> Path:
        folder = Path(tempfile.mkdtemp(prefix="pistorm-scummvm-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "scummvm.ini").write_text(text)
        return folder / "scummvm.ini"

    def games(self) -> list[packages.Package]:
        return [p for p in packages.CATALOGUE if p.scummvm is not None]

    def made(self, chosen, source=None) -> str:
        scummvm = packages.CATALOGUE_BY_KEY["scummvm"]
        (item,) = scummvm.download.made
        return item.make(source or self.ini(), frozenset(chosen)).decode()

    def test_every_freeware_game_gets_a_section_where_it_is(self):
        self.assertTrue(self.games())
        text = self.made([p.key for p in self.games()])
        self.assertTrue(text.startswith("[scummvm]\nsavepath="),
                        "its own settings are kept")
        for package in self.games():
            with self.subTest(package.key):
                section = re.search(
                    rf"(?ms)^\[{package.scummvm.game}\]\n(.*?)(?:\n\n|\Z)",
                    text).group(1)
                self.assertIn(f"engineid={package.scummvm.engine}", section)
                drawer = package.download.items[0][1].split("/")[-1]
                self.assertIn(f"path=PROGDIR:games/{drawer}/", section)

    def test_only_the_games_chosen(self):
        text = self.made([])
        self.assertNotIn("engineid=", text)

    def test_a_game_already_listed_is_not_listed_twice(self):
        game = self.games()[0]
        text = self.made([game.key], self.ini(
            f"[scummvm]\n\n[{game.scummvm.game}]\npath=elsewhere\n"))
        self.assertEqual(text.count(f"[{game.scummvm.game}]"), 1)


class TheProcessorChoosesTheDrawer(unittest.TestCase):
    """One archive, a drawer of same-named files per processor.

    AmiSSL ships its libraries this way and its installer asks which drawer
    to copy; the card gets the one for its machine, and only that one, since
    two drawers onto one destination would leave whichever came last.
    """

    def per_cpu(self) -> list[packages.Package]:
        return [p for p in packages.CATALOGUE
                if p.download and p.download.cpu_items]

    def test_each_processor_gets_exactly_one_processors_drawers(self):
        self.assertTrue(self.per_cpu(), "AmiSSL at least is built this way")
        for package in self.per_cpu():
            listed = package.download.cpu_items
            groups = {value: [(i, d) for v, i, d in listed if v == value]
                      for value, _i, _d in listed}
            for cpu in list(machines.Cpu) + [None]:
                with self.subTest(package.key, cpu=cpu):
                    chosen = package.archive(cpu)
                    self.assertFalse(chosen.cpu_items)
                    added = [pair for pair in chosen.items
                             if pair not in package.download.items]
                    self.assertIn(added, list(groups.values()))

    def test_a_68060_gets_its_own_and_a_pistorm_the_68040s(self):
        amissl = packages.CATALOGUE_BY_KEY["amissl"]
        for cpu, build in ((machines.Cpu.M68060, "68060"),
                           (machines.PISTORM_CPU, "68020-40"),
                           (None, "68020-40")):
            with self.subTest(cpu=cpu):
                inside = [i for i, _d in amissl.archive(cpu).items
                          if "/AmiSSL/" in i]
                self.assertEqual(inside, [f"Libs/AmigaOS3/AmiSSL/{build}"])


class AnArchiveThatWrapsItselfInADrawer(unittest.TestCase):
    """Some archives unpack as one drawer holding their contents.

    The drawer is usually named after the release - ``Poseidon-6.1-040`` - so
    writing it into the catalogue's paths would tie the entry to one version
    and one processor and break silently at the next: every item would log
    "is not in the archive" and the card would go out with the software
    missing, which is exactly what the first attempt at this did.
    """

    def archive(self, *paths: str) -> Path:
        root = Path(tempfile.mkdtemp(prefix="pistorm-wrap-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for path in paths:
            made = root / path
            made.parent.mkdir(parents=True, exist_ok=True)
            made.write_text("x")
        return root

    def test_a_path_is_found_inside_the_one_drawer(self):
        root = self.archive("Poseidon-6.1-040/Libs/poseidon.library")
        found = packages.inside_archive(root, "Libs/poseidon.library")
        self.assertTrue(found.exists())
        self.assertEqual(found.parent.parent.name, "Poseidon-6.1-040")

    def test_a_path_at_the_top_is_never_moved(self):
        #  This may only turn "not in the archive" into a file. An archive
        #  with a drawer of the same name at both levels keeps the behaviour
        #  it always had.
        root = self.archive("Libs/thing.library",
                            "Wrapper/Libs/thing.library")
        found = packages.inside_archive(root, "Libs/thing.library")
        self.assertEqual(found, root / "Libs/thing.library")

    def test_several_drawers_are_left_alone(self):
        root = self.archive("One/x", "Two/y")
        found = packages.inside_archive(root, "Libs/nothing")
        self.assertEqual(found, root / "Libs/nothing")
        self.assertFalse(found.exists())


class ASettingOnlyTheHardwareKnows(unittest.TestCase):
    """A startup line can carry a value no archive and no catalogue can supply.

    ``AddUSBHardware`` needs a unit number, and which unit is a fact about
    which socket somebody chose on which Raspberry Pi.  The same rule Birdie
    taught applies: a line that cannot be filled in is not written at all,
    because a command that runs, succeeds at nothing and says so to nobody is
    worse than no command.
    """

    def usb(self) -> packages.Package:
        found = [p for p in packages.CATALOGUE
                 if packages.USB_UNIT in " ".join(p.startup)]
        return found[0]

    def test_the_line_is_filled_in_from_the_setting(self):
        lines = packages.complete_startup(self.usb(), [],
                                          {packages.USB_UNIT: "1"})
        self.assertTrue(any(line.rstrip().endswith(" 1") for line in lines),
                        lines)
        self.assertFalse(any("{" in line for line in lines), lines)

    def test_without_it_no_line_is_written_at_all(self):
        self.assertIsNone(packages.complete_startup(self.usb(), []))
        self.assertIsNone(packages.complete_startup(self.usb(), [], {}))

    def test_the_question_is_only_asked_where_something_needs_it(self):
        self.assertTrue(packages.wants_setting([self.usb().key],
                                               packages.USB_UNIT))
        others = [p.key for p in packages.CATALOGUE
                  if packages.USB_UNIT not in " ".join(p.startup)
                  and self.usb().key not in p.requires]
        self.assertFalse(packages.wants_setting(others, packages.USB_UNIT))

    def test_a_card_that_cannot_answer_says_so_before_it_is_written(self):
        #  Silently leaving the line out is right and would be invisible: the
        #  software lands, Workbench shows it, and it was never started.
        from pistorm_imager.core import builder                  # noqa: PLC0415
        config = builder.BuildConfig(target="/tmp/x", machine_key="a500",
                                     pi_model="pi3",      # no xHCI at all
                                     package_keys=[self.usb().key])
        said = " ".join(config.concerns())
        self.assertIn(self.usb().label, said)
        self.assertIn("not started", said)
        self.assertEqual(
            builder._package_startup_lines(config, credit={}),
            [line for line in
             builder._package_startup_lines(config, credit={})
             if "AddUSBHardware" not in line],
            "a line with a gap in it must never be written")


class PackagesWithoutAnInstallerIconSayTheyAreRunByHand(unittest.TestCase):
    def test_the_flagged_ones_are_staged_installers(self):
        flagged = {p.key for p in packages.CATALOGUE if p.run_by_hand}
        self.assertEqual(flagged, {"kingcon", "toolsdaemon", "picasso96"})
        for key in flagged:
            self.assertTrue(packages.installs_itself(
                packages.CATALOGUE_BY_KEY[key]), key)

    def test_the_first_boot_lines_make_no_hedge(self):
        from pistorm_imager.core import firstboot
        for line in (firstboot.SAYS[firstboot.NOW],
                     firstboot.SAYS[firstboot.FIRST_BOOT]):
            self.assertNotIn("otherwise", line)


class Fat95FollowsItsReleaseLayout(unittest.TestCase):
    """The pinned release, and the paths inside it, as read from its archive."""

    def setUp(self):
        self.package = packages.CATALOGUE_BY_KEY["fat95"]

    def test_the_pin_and_the_note_name_the_same_release(self):
        self.assertIn("v20261218", self.package.download.path)
        self.assertIn("fat95 5.2", self.package.note)

    def test_the_library_comes_from_the_small_build(self):
        """The release keeps ptable.library under libs/small and libs/full;
        small is the one its installer picks."""
        inside = [i for i, _dest in self.package.download.items]
        self.assertIn("fat95/libs/small/68020/ptable.library", inside)
        self.assertNotIn("fat95/libs/68020/ptable.library", inside)


class WarpPngNamesItsRelease(unittest.TestCase):
    def test_the_note_names_the_current_release(self):
        self.assertIn("45.28", packages.CATALOGUE_BY_KEY["warppng"].note)


class IgameOpensOneCollection(unittest.TestCase):
    """3.0.0 keeps its lists as collections; the card gets one, opened first."""

    def test_the_default_collection_is_the_one_it_opens(self):
        package = packages.CATALOGUE_BY_KEY["igame"]
        prefs = {w.name: w.text for w in package.download.write}
        self.assertIn("default_collection=Default\n", prefs["igame.prefs"])
        self.assertEqual(package.content_section, "Default")
