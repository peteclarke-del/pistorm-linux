"""AmigaOS 3.5 and 3.9: the CD reader, the disc layouts, and the BoingBags.

The ISO fixtures are built with ``genisoimage`` rather than by a writer of our
own.  That is deliberate, and it is the same reason the FFS writer is checked
against ``amitools``: a reader and a writer that share an assumption agree with
each other perfectly and are both wrong.  Where ``genisoimage`` is missing the
tests that need it skip rather than pretend.

The real discs are used when they are present, and skipped when they are not,
in the same way the file system tests use the Workbench disks in ``samples/``.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pistorm_imager.core import (amigacd, amigafs, amigaos,  # noqa: E402
                                 bbupdate, boingbag, iso9660, util)
from pistorm_imager.core.machines import (Accelerator, Cpu,          # noqa: E402
                                          MACHINES_BY_KEY)
from pistorm_imager.core.util import Progress                        # noqa: E402

HAVE_GENISOIMAGE = shutil.which("genisoimage") or shutil.which("mkisofs")
HAVE_7Z = shutil.which("7z") or shutil.which("7za")

#  The user's own discs, if this is the machine they live on.  Nothing here
#  depends on them; they are the check that the synthetic shapes match reality.
REAL_DISCS = {
    "3.2": next((p for p in (Path(base) / Path.home().name / "18TB" / "AmigaOS3.2CD.iso"
                 for base in ("/media", "/run/media")) if p.exists()),
                Path("/media") / Path.home().name / "18TB" / "AmigaOS3.2CD.iso"),
    "3.5": Path.home() / "Downloads" / "AmigaOS3.5.iso",
    "3.9": Path.home() / "Downloads" / "AmigaOS39.iso",
}

FLOPPY_BLOCKS = 1760
SCRIPT, PURE = 0x40, 0x20
#  The models whose Kickstart modules the synthetic 3.2 disc carries.
MODELS = ("A500", "A600", "A1200")


def compress(data: bytes) -> bytes:
    """A ``.Z`` stream, written without a compressor to agree with.

    Every byte goes out as a nine-bit code of its own, and the table is
    cleared often enough that the width never has to grow - 248 codes at a
    time, which is a whole number of the eight-code groups the format pads
    to.  Nothing is saved; it is the format that is being tested.
    """
    codes: list[int] = []
    for start in range(0, len(data), 247):
        codes += list(data[start:start + 247])
        if start + 247 < len(data):
            codes.append(256)
    return pack(codes)


def pack(codes: list[int]) -> bytes:
    """Nine-bit codes as a ``.Z`` stream holds them, low bit first."""
    out = bytearray(b"\x1f\x9d\x90")
    buffer = held = 0
    for code in codes:
        buffer |= code << held
        held += 9
        while held >= 8:
            out.append(buffer & 0xFF)
            buffer >>= 8
            held -= 8
    if held:
        out.append(buffer & 0xFF)
    return bytes(out)


def make_floppy(path: Path, name: str, files: dict) -> Path:
    """A floppy image holding ``files``: path -> bytes, or (bytes, protect)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w+b") as handle:
        handle.truncate(FLOPPY_BLOCKS * amigafs.BLOCK)
        volume = amigafs.VolumeWriter.format(handle, 0, FLOPPY_BLOCKS, name)
        for relative, content in files.items():
            data, protect = content if isinstance(content, tuple) \
                else (content, 0)
            drawer, _, leaf = relative.rpartition("/")
            parent = volume.makedirs(drawer) if drawer else volume.root
            volume.write_file(parent, leaf, data, protect=protect)
        volume.close()
    return path


def floppy_files(release) -> dict:
    """What each floppy of a release has to hold for every layer to be met."""
    disks: dict[str, dict] = {}
    for layer in release.layers:
        if not layer.source.lower().endswith(amigacd.FLOPPY_SUFFIX):
            continue
        names = [layer.source.replace(amigacd.MODEL, model)
                 for model in MODELS] if amigacd.MODEL in layer.source \
            else [layer.source.replace("*", "DE")]
        for name in names:
            files = disks.setdefault(name, {"Disk.info": b"icon"})
            leaf = layer.within.rpartition("/")[2]
            if "." in leaf or leaf in ("Installer", "DAControl", "DiskDoctor",
                                       "Startup-HardDrive", "Release",
                                       "MMU-Configuration"):
                files[layer.within] = layer.label.encode()
            else:
                top = next((pattern.replace("*", "x") for pattern in layer.only),
                           "afile")
                files[f"{layer.within}/{top}".lstrip("/")] = \
                    layer.label.encode()
    return disks


def make_disc_tree(release, tree: Path, floppies: dict | None = None) -> Path:
    """Lay a release out as its disc has it, floppy images and all."""
    for layer in release.layers:
        if not layer.source.lower().endswith(amigacd.FLOPPY_SUFFIX):
            write(tree / layer.source / "afile", b"content")
    found = floppy_files(release)
    for name, files in (floppies or {}).items():
        found.setdefault(name, {}).update(files)
    for name, files in found.items():
        make_floppy(tree / name, Path(name).stem, files)
    if release.roms:
        for name in ("kicka1200.rom", "kickCDTVa1000a500a2000a600.rom"):
            write(tree / release.roms / name, rom(47, 96))
    return tree


def make_iso(tree: Path, output: Path, *, joliet: bool = False,
             rock_ridge: bool = False, volume: str = "TestVol") -> Path:
    """Master an ISO from a directory, using an independent implementation."""
    command = [HAVE_GENISOIMAGE, "-quiet", "-V", volume, "-o", str(output)]
    if joliet:
        command.append("-J")
    if rock_ridge:
        command.append("-R")
    command.append(str(tree))
    subprocess.run(command, check=True)
    return output


def write(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class TheIsoReader(unittest.TestCase):
    """Reading an ISO 9660 image, in the three dialects that turn up."""

    @classmethod
    def setUpClass(cls):
        if not HAVE_GENISOIMAGE:
            raise unittest.SkipTest("genisoimage is not installed")
        cls.scratch = Path(tempfile.mkdtemp(prefix="pistorm-iso-test-"))
        tree = cls.scratch / "tree"
        write(tree / "Workbench3.9" / "Libs" / "icon.library", b"hello")
        write(tree / "Workbench3.9" / "WBStartup" / "AmiDock", b"dock")
        write(tree / "Workbench3.9" / "MixedCase Name.info", b"icon")
        cls.plain = make_iso(tree, cls.scratch / "plain.iso")
        cls.joliet = make_iso(tree, cls.scratch / "joliet.iso", joliet=True)
        cls.rr = make_iso(tree, cls.scratch / "rr.iso", rock_ridge=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def test_the_volume_name_is_read(self):
        with iso9660.IsoImage.open(self.plain) as iso:
            self.assertEqual(iso.volume_name, "TestVol")

    def test_rock_ridge_restores_the_real_spelling(self):
        """The bug this would otherwise ship: an all-upper-case Workbench.

        Plain ISO 9660 upper-cases and truncates, so a reader that stopped
        there would put AMIDOCK in WBStartup - and Workbench draws an icon's
        label from the file name.
        """
        with iso9660.IsoImage.open(self.plain) as iso:
            plain = {e.name for e in iso.listdir(iso.root())}
        with iso9660.IsoImage.open(self.rr) as iso:
            self.assertFalse(iso.joliet, "this disc has no Joliet to fall back on")
            real = {e.name for e in iso.listdir(iso.root())}
            names = {e.name for e in
                     iso.listdir(iso.find("Workbench3.9/WBStartup"))}
        self.assertNotIn("Workbench3.9", plain)      # proves the fixture bites
        self.assertIn("Workbench3.9", real)
        self.assertIn("AmiDock", names)

    def test_joliet_is_preferred_and_gives_the_real_spelling(self):
        with iso9660.IsoImage.open(self.joliet) as iso:
            self.assertTrue(iso.joliet)
            self.assertIn("MixedCase Name.info",
                          {e.name for e in iso.listdir(iso.find("Workbench3.9"))})

    def test_the_version_suffix_is_stripped(self):
        with iso9660.IsoImage.open(self.plain) as iso:
            for entry in iso.walk():
                self.assertNotIn(";", entry[1].name)

    def test_files_read_back_byte_for_byte(self):
        for image in (self.plain, self.joliet, self.rr):
            with iso9660.IsoImage.open(image) as iso:
                entry = next(e for _p, e in iso.walk()
                             if not e.is_dir and e.size == 5)
                self.assertEqual(iso.read(entry), b"hello")

    def test_find_is_case_insensitive(self):
        with iso9660.IsoImage.open(self.rr) as iso:
            for spelling in ("Workbench3.9/Libs", "workbench3.9/libs",
                             "WORKBENCH3.9/LIBS"):
                self.assertIsNotNone(iso.find(spelling), spelling)

    def test_a_missing_path_is_none_not_an_error(self):
        with iso9660.IsoImage.open(self.rr) as iso:
            self.assertIsNone(iso.find("Workbench3.9/NotThere/AtAll"))

    def test_extract_writes_the_same_bytes(self):
        with iso9660.IsoImage.open(self.rr) as iso:
            entry = iso.find("Workbench3.9/Libs/icon.library")
            out = iso.extract(entry, self.scratch / "out" / "icon.library")
            self.assertEqual(out.read_bytes(), b"hello")

    def test_something_that_is_not_an_iso_is_refused(self):
        junk = self.scratch / "junk.iso"
        junk.write_bytes(b"\0" * (40 * iso9660.SECTOR))
        self.assertFalse(iso9660.is_iso(junk))
        self.assertTrue(iso9660.is_iso(self.plain))
        with self.assertRaises(iso9660.Iso9660Error):
            iso9660.IsoImage.open(junk)


class RecognisingAnAmigaOsDisc(unittest.TestCase):
    """Telling a 3.5 disc from a 3.9 one, and finding what to copy off it."""

    @classmethod
    def setUpClass(cls):
        if not HAVE_GENISOIMAGE:
            raise unittest.SkipTest("genisoimage is not installed")
        cls.scratch = Path(tempfile.mkdtemp(prefix="pistorm-cd-test-"))
        cls.discs = {}
        for release in amigacd.RELEASES:
            tree = make_disc_tree(release, cls.scratch / release.key)
            cls.discs[release.key] = make_iso(
                tree, cls.scratch / f"{release.key}.iso",
                rock_ridge=True, volume=release.volume)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def test_each_release_is_recognised_by_its_volume_name(self):
        for key, image in self.discs.items():
            match = amigacd.identify(image)
            self.assertIsNotNone(match.release, key)
            self.assertEqual(match.release.key, key)
            self.assertTrue(match.usable, match.label)

    def test_every_layer_is_found_on_a_disc_that_has_them_all(self):
        for key, image in self.discs.items():
            match = amigacd.identify(image)
            self.assertEqual(match.missing, (), f"{key}: {match.missing}")
            self.assertEqual(len(match.present),
                             len(amigacd.RELEASES_BY_KEY[key].layers))

    def test_a_relabelled_disc_is_recognised_by_its_layout(self):
        """A re-mastered disc keeps its trees and loses its name."""
        release = amigacd.RELEASES_BY_KEY["3.9"]
        tree = self.scratch / "relabelled"
        for layer in release.layers:
            write(tree / layer.source / "afile", b"content")
        image = make_iso(tree, self.scratch / "relabelled.iso",
                         rock_ridge=True, volume="SOMEBODYS BACKUP")
        match = amigacd.identify(image)
        self.assertIsNotNone(match.release)
        self.assertEqual(match.release.key, "3.9")

    def test_a_disc_missing_a_required_tree_is_not_usable(self):
        release = amigacd.RELEASES_BY_KEY["3.9"]
        tree = self.scratch / "gutted"
        #  Everything except the Workbench trees, which are the required ones.
        for layer in release.layers:
            if not layer.required:
                write(tree / layer.source / "afile", b"content")
        write(tree / "OS-Version3.9" / "marker", b"x")
        image = make_iso(tree, self.scratch / "gutted.iso",
                         rock_ridge=True, volume=release.volume)
        match = amigacd.identify(image)
        self.assertFalse(match.usable)
        self.assertTrue(any(layer.required for layer in match.missing))

    def test_an_ordinary_disc_is_not_an_amigaos_one(self):
        tree = self.scratch / "other"
        write(tree / "Something" / "else", b"x")
        image = make_iso(tree, self.scratch / "other.iso", rock_ridge=True,
                         volume="MUSIC")
        match = amigacd.identify(image)
        self.assertIsNone(match.release)
        self.assertFalse(match.usable)

    def test_a_file_that_is_not_a_disc_reports_rather_than_raises(self):
        junk = self.scratch / "notadisc.iso"
        junk.write_bytes(b"\0" * 1024)
        match = amigacd.identify(junk)
        self.assertTrue(match.error)
        self.assertFalse(match.usable)

    def test_the_35_disc_lays_31_down_before_35(self):
        """3.5's own Workbench tree is a delta and cannot stand alone.

        It carries no S and no WBStartup, so if the 3.1 trees the disc also
        supplies are not copied first the drive has no Startup-Sequence.
        """
        layers = amigacd.RELEASES_BY_KEY["3.5"].layers
        order = {layer.source: layer.order for layer in layers}
        self.assertLess(order["OS-Version3.1/Workbench3.1"],
                        order["OS-Version3.5/Workbench"])

    def test_the_39_disc_lays_35_down_before_39(self):
        layers = amigacd.RELEASES_BY_KEY["3.9"].layers
        order = {layer.source: layer.order for layer in layers}
        self.assertLess(order["OS-Version3.9/Workbench3.5"],
                        order["OS-Version3.9/Workbench3.9"])

    def test_backdrops_go_where_the_disc_says_and_not_where_it_looks(self):
        """Read out of the disc's own installer, not guessed.

        Extras/Backdrops lands in Prefs/Presets/Backdrops.  "Backdrops" is the
        obvious answer and the wrong one, and a wrong destination makes a
        system that looks installed.
        """
        for release in amigacd.RELEASES:
            backdrops = [layer for layer in release.layers
                         if "backdrops" in layer.source.lower()]
            self.assertEqual(len(backdrops), 1, release.key)
            self.assertEqual(backdrops[0].destination,
                             "Prefs/Presets/Backdrops")


class AmigaOs32IsFloppiesOnADisc(unittest.TestCase):
    """The 3.2 disc holds floppy images, and is installed as its script says.

    Everything here is a thing Install3.2:Install/Install does, and that a
    copy of the floppies one after another would not.
    """

    @classmethod
    def setUpClass(cls):
        if not HAVE_GENISOIMAGE:
            raise unittest.SkipTest("genisoimage is not installed")
        cls.scratch = Path(tempfile.mkdtemp(prefix="pistorm-cd32-test-"))
        cls.release = amigacd.RELEASES_BY_KEY["3.2"]
        cls.guide = b"@database help\n" + b"A line of help. " * 200
        tree = make_disc_tree(cls.release, cls.scratch / "tree", {
            "ADF/Workbench3.2.adf": {
                "S/Startup-sequence": (b"for a floppy", SCRIPT),
                "S/Shell-startup": (b"aliases", SCRIPT),
                "C/Assign": (b"assign", PURE),
                "Libs/exec.library": b"from the Workbench disk",
                "Locale/stray": b"not wanted",
                "Devs.info": icon(),
                "Prefs.info": b"in four colours",
            },
            "ADF/Install3.2.adf": {
                "Update/Startup-HardDrive": (b"for a hard drive", SCRIPT),
                "HDTools/HDToolBox": b"tool",
                "HDTools/Other": b"not a hard disk tool",
            },
            "ADF/Locale-DE.adf": {
                "Help/deutsch/Sys/Workbench.guide.Z": compress(cls.guide),
                "Help/deutsch/Sys/named.Z": b"not compressed at all",
            },
            "ADF/ModulesA500_3.2.adf": {
                "LIBS/exec.library": b"for an A500"},
            "ADF/ModulesA600_3.2.adf": {
                "DEVS/A600/scsi.device": b"the Gayle driver"},
            "ADF/ModulesA1200_3.2.adf": {
                "LIBS/exec.library": b"for an A1200",
                "DEVS/A1200/scsi.device": b"the Gayle driver"},
            "ADF/MMULibs.adf": {"Libs/68030.library": b"for a real 68030",
                                "Configs/other": b"not wanted"},
            "ADF/GlowIcons3.2.adf": {"Prefs.info": b"in colour",
                                     "Trashcan.info": b"for no trashcan"},
        })
        #  Named for the A2000 too, and not a Kickstart at all.
        write(tree / "ROM" / "a2000-extended.rom", b"\0" * (256 * 1024))
        cls.disc = make_iso(tree, cls.scratch / "os32.iso", rock_ridge=True,
                            volume=cls.release.volume)
        cls.match = amigacd.identify(cls.disc)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def stage(self, machine="a1200", **given) -> Path:
        into = Path(tempfile.mkdtemp(dir=self.scratch))
        amigacd.stage(self.match, into, machine=MACHINES_BY_KEY[machine],
                      **given)
        return into

    def test_the_disc_is_recognised_and_every_layer_found(self):
        self.assertEqual(self.match.release.key, "3.2")
        self.assertTrue(self.match.usable, self.match.label)
        self.assertEqual(self.match.missing, ())

    def test_a_relabelled_disc_is_recognised_by_its_floppies(self):
        tree = make_disc_tree(self.release, self.scratch / "relabelled")
        image = make_iso(tree, self.scratch / "relabelled.iso",
                         rock_ridge=True, volume="MY BACKUP")
        self.assertEqual(amigacd.identify(image).release.key, "3.2")

    def test_the_boot_script_is_the_hard_drive_one(self):
        """Not the one on the Workbench disk, which is for a floppy."""
        staged = self.stage()
        scripts = [p.name for p in (staged / "S").iterdir()
                   if p.name.lower() == "startup-sequence"]
        self.assertEqual(scripts, ["Startup-Sequence"])
        self.assertEqual((staged / "S" / "Startup-Sequence").read_bytes(),
                         b"for a hard drive")

    def test_what_the_script_leaves_on_the_floppy_is_left(self):
        staged = self.stage()
        self.assertFalse((staged / "Locale" / "stray").exists())
        self.assertFalse((staged / "Tools" / "Other").exists())
        self.assertTrue((staged / "Tools" / "HDToolBox").exists())
        self.assertFalse((staged / "Configs").exists())

    def test_compressed_files_are_expanded_under_their_own_name(self):
        help_drawer = self.stage() / "Locale" / "Help" / "deutsch" / "Sys"
        self.assertEqual((help_drawer / "Workbench.guide").read_bytes(),
                         self.guide)
        self.assertFalse((help_drawer / "Workbench.guide.Z").exists())
        #  Named like one and not one: copied, not refused.
        self.assertEqual((help_drawer / "named").read_bytes(),
                         b"not compressed at all")

    def test_drawers_spelled_two_ways_are_one_drawer(self):
        """LIBS on one floppy and Libs on another, which AmigaDOS reads alike."""
        staged = self.stage(kickstart_version=40)
        spellings = [p.name for p in staged.iterdir()
                     if p.name.lower() == "libs"]
        self.assertEqual(len(spellings), 1, spellings)

    def test_an_old_kickstart_gets_the_modules_for_its_own_machine(self):
        for machine, model in (("a500", "A500"), ("a1000", "A500"),
                               ("a1200", "A1200")):
            staged = self.stage(machine, kickstart_version=40)
            self.assertEqual((staged / "Libs" / "exec.library").read_bytes(),
                             f"for an {model}".encode(), machine)

    def test_a_driver_two_models_share_is_staged_for_both(self):
        """LoadModule picks the drawer by the machine it finds itself on.

        A card written for an A1200 and put in an A600 has to find its
        driver there too, or every drive past 4 GB is uninitialised.
        """
        for machine, other in (("a1200", "A600"), ("a600", "A1200")):
            staged = self.stage(machine, kickstart_version=40)
            self.assertEqual(
                (staged / "Devs" / other / "scsi.device").read_bytes(),
                b"the Gayle driver", machine)

    def test_a_driver_that_differs_is_not_staged_for_another_model(self):
        tree = make_disc_tree(self.release, self.scratch / "differs", {
            "ADF/ModulesA600_3.2.adf": {
                "DEVS/A600/scsi.device": b"another driver"},
            "ADF/ModulesA1200_3.2.adf": {
                "DEVS/A1200/scsi.device": b"the Gayle driver"},
        })
        match = amigacd.identify(make_iso(
            tree, self.scratch / "differs.iso", rock_ridge=True,
            volume=self.release.volume))
        into = Path(tempfile.mkdtemp(dir=self.scratch))
        amigacd.stage(match, into, machine=MACHINES_BY_KEY["a1200"],
                      kickstart_version=40)
        self.assertTrue((into / "Devs" / "A1200" / "scsi.device").is_file())
        self.assertFalse((into / "Devs" / "A600").exists())

    def test_a_32_kickstart_is_given_no_modules(self):
        staged = self.stage(kickstart_version=47)
        self.assertEqual((staged / "Libs" / "exec.library").read_bytes(),
                         b"from the Workbench disk")

    def test_a_kickstart_nobody_chose_is_treated_as_the_old_one(self):
        staged = self.stage(kickstart_version=None)
        self.assertEqual((staged / "Libs" / "exec.library").read_bytes(),
                         b"for an A1200")

    def test_a_real_processor_gets_its_library_and_emu68_does_not(self):
        """The boot script waits for a key when a 68030 has none.

        Emu68 has one of its own in the kernel, and the disc's would be built
        on an MMU it has not got.
        """
        library = Path("Libs") / "68030.library"
        self.assertFalse((self.stage() / library).exists(), "Emu68")
        self.assertFalse((self.stage(real_cpu=Cpu.M68020) / library).exists(),
                         "a 68020 needs none")
        for cpu in (Cpu.M68030, Cpu.M68040, Cpu.M68060):
            self.assertTrue((self.stage(real_cpu=cpu) / library).exists(), cpu)

    def test_glowicons_are_a_question_and_the_answer_is_yes(self):
        self.assertEqual((self.stage() / "Prefs.info").read_bytes(),
                         b"in colour", "with nobody asked")
        plain = self.stage(options=[])
        self.assertEqual((plain / "Prefs.info").read_bytes(),
                         b"in four colours")
        self.assertTrue(amigacd._Staging(plain).find("Disk.info"))
        self.assertTrue((plain / "Storage.info").exists())
        glowing = self.stage(options=["glowicons"])
        self.assertEqual((glowing / "Prefs.info").read_bytes(), b"in colour")
        self.assertFalse((glowing / "Trashcan.info").exists())

    def test_an_option_the_disc_never_asked_is_not_honoured(self):
        self.assertEqual(self.release.chosen(["glowicons", "invented"]),
                         frozenset({"glowicons"}))
        self.assertEqual(amigacd.RELEASES_BY_KEY["3.9"].chosen(["glowicons"]),
                         frozenset())

    def test_icons_are_put_where_the_script_puts_them(self):
        import struct                                          # noqa: PLC0415
        """Only the four-colour icons: the GlowIcons disk brings its own."""
        plain = self.stage(options=[])
        data = (plain / "Devs.info").read_bytes()
        self.assertEqual(struct.unpack_from(">ii", data, 58), (270, 4))
        data = (plain / "Storage.info").read_bytes()
        self.assertEqual(struct.unpack_from(">ii", data, 58), (270, 38))
        self.assertEqual(struct.unpack_from(">hhhh", data, 78),
                         (480, 77, 110, 199))

    def test_the_drawers_the_script_makes_are_made(self):
        staged = self.stage()
        for drawer in self.release.drawers:
            self.assertTrue(amigacd._Staging(staged).find(drawer), drawer)

    def test_protection_bits_reach_the_volume(self):
        """A script is only run by name with its script bit set."""
        staged = self.stage()
        image = self.scratch / "volume.hdf"
        blocks = 8192
        with open(image, "w+b") as handle:
            handle.truncate(blocks * amigafs.BLOCK)
            volume = amigafs.VolumeWriter.format(handle, 0, blocks, "System")
            amigaos.install_tree(volume, staged, "", Progress())
            volume.close()
        with open(image, "rb") as handle:
            volume = amigafs.Volume(handle)
            self.assertEqual(volume.find("S/Shell-startup").protect & 0xFF,
                             SCRIPT)
            self.assertEqual(volume.find("S/Startup-Sequence").protect & 0xFF,
                             SCRIPT)
            self.assertEqual(volume.find("C/Assign").protect & 0xFF, PURE)
            sidecars = [path for path, _entry in volume.walk()
                        if path.lower().endswith(amigaos.SIDECAR_SUFFIX)]
        self.assertEqual(sidecars, [])

    def test_the_disc_gives_each_machine_the_kickstart_written_for_it(self):
        into = Path(tempfile.mkdtemp(dir=self.scratch))
        for machine, name in (("a1200", "kicka1200.rom"),
                              ("a500", "kickCDTVa1000a500a2000a600.rom"),
                              ("a600", "kickCDTVa1000a500a2000a600.rom")):
            found = amigacd.kickstart_on_disc(
                self.match, MACHINES_BY_KEY[machine], into)
            self.assertIsNotNone(found, machine)
            self.assertTrue(found.path.name.endswith(name), found.path.name)
            self.assertEqual(found.version, 47)

    def test_something_in_the_rom_drawer_that_is_no_kickstart_is_passed(self):
        """The real disc keeps the CDTV's extended ROM beside them."""
        into = Path(tempfile.mkdtemp(dir=self.scratch))
        found = amigacd.kickstart_on_disc(
            self.match, MACHINES_BY_KEY["a2000"], into)
        self.assertTrue(found.path.name.endswith(
            "kickCDTVa1000a500a2000a600.rom"), found.path.name)

    def test_a_disc_with_no_kickstarts_offers_none(self):
        release = amigacd.RELEASES_BY_KEY["3.9"]
        match = amigacd.CdMatch(self.disc, release=release)
        self.assertIsNone(amigacd.kickstart_on_disc(
            match, MACHINES_BY_KEY["a1200"], self.scratch))

    def prepare(self, **given):
        """What the build makes of the disc, and the setup it carries on with."""
        from pistorm_imager.core import builder                # noqa: PLC0415
        workdir = Path(tempfile.mkdtemp(dir=self.scratch))
        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target=str(workdir / "card.img"),
            image_size=256 * 1024 * 1024, os_cd=str(self.disc),
            amiga_partitions=[builder.AmigaPartitionSpec(
                name="DH0", size=None, dostype="FFS-INTL", bootable=True)],
            **given)
        config = builder._prepare_os_cd(config, workdir, Progress())
        return config, workdir / "amigaos"

    def test_a_pistorm_with_no_kickstart_is_given_the_discs(self):
        """Emu68 loads its Kickstart from a file, and the disc has the file."""
        config, staged = self.prepare(machine_key="a500")
        self.assertTrue(config.kickstart_path.endswith(
            "kickCDTVa1000a500a2000a600.rom"), config.kickstart_path)
        self.assertEqual((staged / "Libs" / "exec.library").read_bytes(),
                         b"from the Workbench disk",
                         "and a 3.2 ROM wants no modules")

    def test_a_kickstart_somebody_chose_is_the_one_used(self):
        chosen = self.scratch / "chosen.rom"
        chosen.write_bytes(rom(40, 68))
        config, staged = self.prepare(machine_key="a1200",
                                      kickstart_path=str(chosen))
        self.assertEqual(config.kickstart_path, str(chosen))
        self.assertEqual((staged / "Libs" / "exec.library").read_bytes(),
                         b"for an A1200")

    def test_a_pistorm_drive_on_the_ide_port_waits_for_emu68(self):
        """The A1200's own 68EC020 starts first, on the ROM on the board.

        While the Pi is still starting Emu68 it found the CF card on the IDE
        port and booted it: a 3.2 system on a 3.1 ROM, which stopped with a
        software failure before Emu68 took over. The drive now waits for
        the Kickstart Emu68 loads - the boot card's, or the disc's own.
        """
        from pistorm_imager.core import builder                # noqa: PLC0415
        chosen = self.scratch / "boot-card.rom"
        chosen.write_bytes(rom(47, 96))
        for given in ({"kickstart_path": str(chosen)}, {}):
            _config, staged = self.prepare(
                machine_key="a1200", amiga_only=True, install_emu68=False,
                **given)
            sequence = (staged / "S" / "Startup-Sequence").read_text(
                encoding="latin-1")
            with self.subTest(given=given):
                self.assertTrue(sequence.index("exec.library 47")
                                < sequence.index("for a hard drive"),
                                "asked before anything else is run")
                self.assertIn(f"Wait {builder.EMU68_WAIT_SECONDS}", sequence)

    def test_only_a_drive_the_boards_own_rom_can_reach_waits(self):
        #  A PiStorm's own card is on the Pi, which nothing but Emu68 sees;
        #  a real accelerator has no Emu68 to wait for.
        for given in ({"install_emu68": True},
                      {"accelerator": "accelerator", "accelerator_cpu": "68030",
                       "amiga_only": True, "install_emu68": False}):
            _config, staged = self.prepare(machine_key="a1200", **given)
            with self.subTest(given=given):
                self.assertNotIn("waiting for the PiStorm", (
                    staged / "S" / "Startup-Sequence").read_text(
                        encoding="latin-1"))

    def test_a_rom_chip_is_never_assumed_to_be_the_newer_one(self):
        """A file says nothing about what is soldered to the board.

        Taken at its word, a 3.2 ROM file chosen for a machine that boots
        from its own chip would leave the modules off, and a 3.1 chip cannot
        start 3.2 without them.
        """
        newer = self.scratch / "newer.rom"
        newer.write_bytes(rom(47, 96))
        for given in ({}, {"kickstart_path": str(newer)}):
            config, staged = self.prepare(
                machine_key="a500", accelerator="accelerator",
                accelerator_cpu="68030", amiga_only=True,
                install_emu68=False, **given)
            self.assertEqual(config.kickstart_path,
                             given.get("kickstart_path", ""),
                             "and it is not handed the disc's either")
            self.assertEqual((staged / "Libs" / "exec.library").read_bytes(),
                             b"for an A500", given)
            self.assertTrue((staged / "Libs" / "68030.library").is_file())

    def test_it_runs_on_a_68000_and_on_any_kickstart_from_31(self):
        def check(kickstart, accelerator=Accelerator.STOCK):
            return amigacd.requirements(
                self.release, MACHINES_BY_KEY["a500"], accelerator,
                kickstart_version=kickstart)
        for version in (40, 46, 47):
            self.assertEqual(check(version), [], version)
        self.assertIn("Kickstart", check(39)[0])

    def test_famios_is_refused_below_a_68030_and_offered_on_a_pistorm(self):
        def check(machine, accelerator, cpu=None, options=("famios",)):
            return amigacd.requirements(
                self.release, MACHINES_BY_KEY[machine], accelerator,
                card_cpu=cpu, options=list(options))
        self.assertIn("FamiOS", check("a500", Accelerator.STOCK)[0])
        self.assertIn("FamiOS", check("a1200", Accelerator.STOCK)[0])
        self.assertIn("FamiOS", check(
            "a1200", Accelerator.ACCELERATOR, Cpu.M68020)[0])
        self.assertEqual(check("a1200", Accelerator.ACCELERATOR,
                               Cpu.M68030), [])
        self.assertEqual(check("a500", Accelerator.PISTORM), [])
        self.assertEqual(check("a500", Accelerator.STOCK, options=()), [],
                         "and nothing is said when it was not asked for")

    def test_famios_is_installed_after_the_disc_and_the_licence_is_needed(self):
        from unittest import mock                              # noqa: PLC0415
        from pistorm_imager.core import builder, famios        # noqa: PLC0415
        files = {
            "Install": "(set #x 1)\n", "DISCLAIMER.txt": "As is.\n",
            "Files/FamiOS/Version": "2026-12-22.1439\n",
            "Files/FamiOS/Legal/LICENSE.txt": "Licence\n",
            "Files/FamiOS/Start": "; start\n",
            "Files/FamiOS/Theme/wall": "wall",
            "Files/FamiOS/Download.info": "icon",
            "Files/FamiOS.info": "icon",
            "Files/Fonts/F.font": "font",
            "Files/AmiMate/Programs/mate": "bin",
            "Files/AmiMate/Profiles/P.md": "p",
            "Files/AmiMate/WBStartup/AmiMate.info": "icon",
        }
        archive = self.scratch / "famios-install.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for name, data in files.items():
                bundle.writestr(name, data)

        def fetched(progress, into):
            return famios.unpack(archive, into / "unpacked")

        wanted = dict(machine_key="a500", accelerator="pistorm",
                      os_cd_options=["famios"])
        with self.assertRaisesRegex(RuntimeError, "licence"):
            self.prepare(**wanted)
        with mock.patch.object(famios, "prepare", side_effect=fetched):
            config, staged = self.prepare(famios_licence_accepted=True,
                                          **wanted)
        self.assertTrue((staged / "FamiOS" / "Start").is_file())
        self.assertIn(";BEGIN FamiOS", config.famios_startup)
        self.assertIn("FamiOS 2026-12-22.1439", config.famios_build)
        self.assertEqual(
            builder._package_startup_lines(config)[-3:],
            ["   Execute SYS:FamiOS/Start", "EndIf", ";END FamiOS"])
        config = builder.BuildConfig(
            os_cd=str(self.disc), os_cd_release="3.2",
            os_cd_options=["famios"])
        self.assertTrue(config.wants_famios())
        self.assertIn("FamiOS needs its licence accepted.",
                      config.validate())


def rom(version: int, revision: int) -> bytes:
    """A Kickstart as far as its header goes, which is as far as is read."""
    import struct                                              # noqa: PLC0415
    data = bytearray(512 * 1024)
    data[0:2] = b"\x11\x14"
    struct.pack_into(">HH", data, 12, version, revision)
    return bytes(data)


def icon() -> bytes:
    """A drawer icon: a DiskObject with DrawerData after it."""
    import struct                                              # noqa: PLC0415
    data = bytearray(78 + 56)
    struct.pack_into(">H", data, 0, 0xE310)
    data[48] = 2
    struct.pack_into(">I", data, 66, 1)
    return bytes(data)


class TheSidecarBesideAStagedFile(unittest.TestCase):
    """What a Linux directory cannot hold about an Amiga file."""

    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="pistorm-sidecar-test-"))
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)

    def test_everything_written_is_read_back(self):
        target = self.scratch / "PCD"
        target.write_bytes(b"x")
        for protect in (0, SCRIPT, PURE, 0x0F, 0x42, 0xFF):
            amigaos.write_sidecar(target, protect, 15808, 162, 1105,
                                  "a comment with spaces")
            known = amigaos.read_sidecar(target)
            self.assertEqual(known.protect, protect)
            self.assertEqual((known.days, known.mins), (15808, 162))
            self.assertEqual(known.comment, "a comment with spaces")

    def test_it_is_written_as_an_emulator_writes_it(self):
        target = self.scratch / "PCD"
        target.write_bytes(b"x")
        amigaos.write_sidecar(target, 0x42)
        self.assertTrue(amigaos.sidecar_of(target).read_text()
                        .startswith("-s--rw-d 1978-01-01 "))

    def test_a_file_that_only_looks_like_one_is_still_a_file(self):
        """Metadata for nothing is not metadata."""
        (self.scratch / "notes.uaem").write_bytes(b"somebody's file")
        self.assertEqual(amigaos.tree_size(self.scratch), (15, 1))


class ExpandingACompressedFile(unittest.TestCase):

    def test_what_went_in_comes_out(self):
        for data in (b"", b"a", b"abc" * 5000, bytes(range(256)) * 9):
            self.assertEqual(util.unlzw(compress(data)), data, len(data))

    def test_a_repeated_code_is_followed_before_it_is_in_the_table(self):
        """The case every LZW reader gets wrong once: a run of one byte.

        Code 257 is the first the table gains, and here it is used by the
        very code that creates it - "a", then "aa" before "aa" is known.
        The codes are assembled by hand, as a compressor would choose them.
        """
        self.assertEqual(util.unlzw(pack([97, 257])), b"aaa")
        self.assertEqual(
            util.unlzw(pack([97, 257, 258, 259, 260, 261, 262, 263, 259])),
            b"a" * 40)

    def test_something_else_is_refused(self):
        with self.assertRaises(ValueError):
            util.unlzw(b"\x1f\x8b\x08 gzip, not compress")


class TheProcessorAndKickstartGate(unittest.TestCase):
    """What may run 3.5 and 3.9, and what may not."""

    def setUp(self):
        self.release = amigacd.RELEASES_BY_KEY["3.9"]

    def check(self, machine_key, accelerator, kickstart=40, card_cpu=None):
        return amigacd.requirements(
            self.release, MACHINES_BY_KEY[machine_key], accelerator,
            card_cpu=card_cpu, kickstart_version=kickstart)

    def test_a_stock_68000_machine_is_refused(self):
        problems = self.check("a500", Accelerator.STOCK)
        self.assertTrue(problems)
        self.assertIn("68020", problems[0])

    def test_an_accelerated_machine_is_allowed(self):
        self.assertEqual(self.check("a500", Accelerator.ACCELERATOR), [])

    def test_a_pistorm_is_allowed_on_every_machine(self):
        for machine in MACHINES_BY_KEY:
            self.assertEqual(self.check(machine, Accelerator.PISTORM), [],
                             machine)

    def test_a_stock_a1200_is_allowed_because_it_has_an_020(self):
        self.assertEqual(self.check("a1200", Accelerator.STOCK), [])

    def test_an_accelerator_that_is_only_an_010_is_refused(self):
        problems = self.check("a500", Accelerator.ACCELERATOR,
                              card_cpu=Cpu.M68010)
        self.assertTrue(problems)

    def test_the_wrong_kickstart_is_refused_whatever_the_processor(self):
        for version in (37, 39, 46, 47):
            problems = self.check("a1200", Accelerator.PISTORM,
                                  kickstart=version)
            self.assertTrue(problems, version)
            self.assertIn("Kickstart", problems[0])

    def test_no_kickstart_chosen_yet_is_not_a_complaint_from_here(self):
        """Not having chosen is a different complaint, and not this one's."""
        self.assertEqual(self.check("a1200", Accelerator.PISTORM,
                                    kickstart=None), [])

    def test_both_faults_are_reported_together(self):
        problems = self.check("a500", Accelerator.STOCK, kickstart=37)
        self.assertEqual(len(problems), 2)

    def test_the_processor_rule_is_recorded_even_though_pistorm_clears_it(self):
        """The requirement belongs to AmigaOS, not to today's accelerator.

        A PiStorm always satisfies it, so this check can only ever refuse a
        stock machine - but the rule is still the software's, and it is stated
        here rather than left implicit in the fact that nothing violates it.
        """
        self.assertEqual(self.release.needs_cpu, Cpu.M68020)
        machine = MACHINES_BY_KEY["a500"]
        self.assertEqual(machine.cpu_fitted(Accelerator.PISTORM), Cpu.M68040)
        self.assertEqual(machine.cpu_fitted(Accelerator.STOCK), Cpu.M68000)


class TheBoingBags(unittest.TestCase):
    """The updates, and which of them this project can apply on its own."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(tempfile.mkdtemp(prefix="pistorm-bb-test-"))
        cls.roots = {}
        for bag in boingbag.BAGS:
            root = cls.scratch / "packs" / bag.root
            for layer in bag.layers:
                write(root / layer.source / "afile", b"content")
            for variant in bag.variants:
                for _rule, source in variant.candidates:
                    write(root / source, b"binary")
            cls.roots[bag.key] = root

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def test_the_packs_are_ordered_as_they_were_published(self):
        for release in ("3.5", "3.9"):
            bags = boingbag.for_release(release)
            self.assertEqual([b.order for b in bags],
                             sorted(b.order for b in bags))

    def test_a_packs_drawer_is_found_however_deeply_it_was_nested(self):
        """BB1-4.lha carries three packs side by side, one level down."""
        for bag in boingbag.BAGS:
            nested = self.scratch / "deep" / "and" / "deeper" / bag.root
            nested.mkdir(parents=True, exist_ok=True)
            found = boingbag.find_root(self.scratch / "deep", bag)
            self.assertEqual(found, nested, bag.key)

    def test_a_pistorm_gets_the_68040_fpu_build(self):
        bag = boingbag.BAGS_BY_KEY["3.9-34"]
        root = self.roots["3.9-34"]
        mpega = next(v for v in bag.variants if v.label == "mpega")
        chosen = boingbag.choose_variant(mpega, MACHINES_BY_KEY["a1200"],
                                         Cpu.M68040, True, root)
        self.assertTrue(chosen.endswith("mpega040FPU.library"), chosen)

    def test_without_an_fpu_the_plain_build_is_taken(self):
        bag = boingbag.BAGS_BY_KEY["3.9-34"]
        root = self.roots["3.9-34"]
        mpega = next(v for v in bag.variants if v.label == "mpega")
        chosen = boingbag.choose_variant(mpega, MACHINES_BY_KEY["a1200"],
                                         Cpu.M68040, False, root)
        self.assertTrue(chosen.endswith("mpega040.library"), chosen)

    def test_a_68060_gets_the_060_xadmaster(self):
        bag = boingbag.BAGS_BY_KEY["3.9-34"]
        root = self.roots["3.9-34"]
        xad = next(v for v in bag.variants if v.label == "xadmaster")
        self.assertTrue(boingbag.choose_variant(
            xad, MACHINES_BY_KEY["a1200"], Cpu.M68060, True, root)
            .endswith("xadmaster_060.library"))
        self.assertTrue(boingbag.choose_variant(
            xad, MACHINES_BY_KEY["a1200"], Cpu.M68040, True, root)
            .endswith("xadmaster_020.library"))

    def test_a_machine_with_no_ide_gets_no_ide_driver(self):
        """Putting an A1200's scsi.device on an A500 would invent hardware."""
        bag = boingbag.BAGS_BY_KEY["3.9-34"]
        root = self.roots["3.9-34"]
        ide = next(v for v in bag.variants if v.label == "IDE driver")
        for machine in ("a500", "a500plus", "a1000", "a2000", "raspi"):
            self.assertEqual(
                boingbag.choose_variant(ide, MACHINES_BY_KEY[machine],
                                        Cpu.M68040, True, root), "", machine)
        for machine in ("a600", "a1200"):
            self.assertTrue(
                boingbag.choose_variant(ide, MACHINES_BY_KEY[machine],
                                        Cpu.M68040, True, root), machine)

    def test_a_candidate_whose_file_is_absent_is_passed_over(self):
        """The packs do not all agree with their own scripts.

        The community release ships one scsi_A600_A1200.device where its
        Installer still names an A600 file and an A1200 file separately, so
        whichever spelling is actually present has to win.
        """
        bag = boingbag.BAGS_BY_KEY["3.9-34"]
        ide = next(v for v in bag.variants if v.label == "IDE driver")
        sparse = self.scratch / "sparse"
        write(sparse / "Files2/Devs/scsi_A600_A1200.device", b"x")
        chosen = boingbag.choose_variant(ide, MACHINES_BY_KEY["a1200"],
                                         Cpu.M68040, True, sparse)
        self.assertTrue(chosen.endswith("scsi_A600_A1200.device"), chosen)

        other = self.scratch / "other"
        write(other / "Files2/Devs/scsi_A1200.device", b"x")
        chosen = boingbag.choose_variant(ide, MACHINES_BY_KEY["a1200"],
                                         Cpu.M68040, True, other)
        self.assertTrue(chosen.endswith("scsi_A1200.device"), chosen)

    def test_a_variant_never_lands_under_its_build_specific_name(self):
        """Every variant is renamed to the name the system looks up."""
        for bag in boingbag.BAGS:
            for variant in bag.variants:
                self.assertTrue(variant.newname)
                for _rule, source in variant.candidates:
                    self.assertNotEqual(Path(source).name, variant.newname)

    @unittest.skipUnless(HAVE_7Z, "7z is needed to build an encrypted archive")
    def test_a_locked_payload_is_detected_and_its_contents_named(self):
        """Named, not counted: "some fixes were skipped" is not actionable."""
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        root = self.scratch / "locked"
        root.mkdir(parents=True, exist_ok=True)
        stage = self.scratch / "stage"
        write(stage / "Libs" / "icon.library", b"payload")
        write(stage / "C" / "Version", b"payload")
        #  From inside the staging directory, so the names in the archive are
        #  the system-relative ones a real payload carries - "Libs/icon.library"
        #  rather than a path off this machine's temporary directory.  7z adds
        #  a .zip suffix to a name that has none, and the real payload is
        #  called "AmigaOS-Update" with no extension at all, so it is put back.
        built = root / "payload.zip"
        subprocess.run([HAVE_7Z, "a", "-tzip", "-psecret", str(built), "."],
                       cwd=stage, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
        built.rename(root / bag.locked_payloads[0])
        self.assertTrue(boingbag.is_locked(root, bag))
        names = boingbag.locked_entries(root, bag)
        self.assertTrue(any(n.endswith("icon.library") for n in names), names)
        progress = Progress()
        self.assertEqual(sorted(boingbag.report_skipped(bag, root, progress)),
                         sorted(names))

    def test_a_pack_with_no_locked_payload_says_so(self):
        for key in ("3.5-1", "3.5-2", "3.9-34"):
            bag = boingbag.BAGS_BY_KEY[key]
            self.assertEqual(bag.locked_payloads, ())
            self.assertFalse(boingbag.is_locked(self.roots[key], bag))
            self.assertEqual(boingbag.locked_entries(self.roots[key], bag), [])

    def test_boingbag_39_2_is_entirely_locked(self):
        """It carries no plain system files at all.

        C and Installer are the Updater's own tooling and Manuals is
        documentation, so a build that cannot run Updater applies nothing of
        it - which is worth stating rather than discovering.
        """
        bag = boingbag.BAGS_BY_KEY["3.9-2"]
        self.assertEqual(bag.layers, ())
        self.assertEqual(len(bag.locked_payloads), 2)


class ApplyingALockedUpdate(unittest.TestCase):
    """The emulator pass, and what it must not leave behind if it fails."""

    @classmethod
    def setUpClass(cls):
        if not HAVE_7Z:
            raise unittest.SkipTest("7z is needed to build an encrypted archive")
        cls.scratch = Path(tempfile.mkdtemp(prefix="pistorm-locked-test-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def make(self, name):
        """A staged system, and a pack whose locked payload replaces part of it."""
        root = self.scratch / name
        staged = root / "System"
        write(staged / "Libs" / "icon.library", b"from the CD")
        write(staged / "C" / "IPrefs", b"from the CD")
        write(staged / "Libs" / "other.library", b"not in the update")
        pack = root / "Pack"
        pack.mkdir(parents=True, exist_ok=True)
        stage = root / "payload"
        write(stage / "Libs" / "icon.library", b"from the update")
        write(stage / "C" / "IPrefs", b"from the update")
        built = pack / "payload.zip"
        subprocess.run([HAVE_7Z, "a", "-tzip", "-psecret", str(built), "."],
                       cwd=stage, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
        built.rename(pack / "AmigaOS-Update")
        return staged, pack

    def test_the_files_the_update_will_write_are_moved_out_of_its_way(self):
        """XAD will not write over a file that is already there.

        Every file a BoingBag carries is one the CD has just installed, so
        without this every single one collides and the update does nothing.
        """
        staged, pack = self.make("clearing")
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        keep = staged.parent / "replaced"
        moved = bbupdate._clear_targets(staged, pack, bag, keep, Progress())
        self.assertEqual(moved, 2)
        self.assertFalse((staged / "Libs" / "icon.library").exists())
        self.assertFalse((staged / "C" / "IPrefs").exists())
        #  A file the update does not carry is left exactly alone.
        self.assertEqual((staged / "Libs" / "other.library").read_bytes(),
                         b"not in the update")

    def test_a_failed_update_leaves_the_system_whole(self):
        """Moved aside, not deleted.

        An update that does not finish would otherwise leave the system
        *missing* the files it was meant to improve - a worse card than the one
        that was there before, and one that still looks like a good build.
        """
        staged, pack = self.make("failing")
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        keep = staged.parent / "replaced"
        bbupdate._clear_targets(staged, pack, bag, keep, Progress())
        restored = bbupdate._restore_targets(staged, keep)
        self.assertEqual(restored, 2)
        self.assertEqual((staged / "Libs" / "icon.library").read_bytes(),
                         b"from the CD")
        self.assertEqual((staged / "C" / "IPrefs").read_bytes(), b"from the CD")
        self.assertFalse(keep.exists())

    def test_what_the_update_did_write_is_kept(self):
        """Restoring must not undo the update's own work."""
        staged, pack = self.make("succeeding")
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        keep = staged.parent / "replaced"
        bbupdate._clear_targets(staged, pack, bag, keep, Progress())
        #  Stand in for the Updater having written one of the two.
        write(staged / "Libs" / "icon.library", b"from the update")
        restored = bbupdate._restore_targets(staged, keep)
        self.assertEqual(restored, 1)
        self.assertEqual((staged / "Libs" / "icon.library").read_bytes(),
                         b"from the update")
        self.assertEqual((staged / "C" / "IPrefs").read_bytes(), b"from the CD")

    def test_the_startup_hook_is_taken_back_off(self):
        """The card must not carry an Updater call that would run on the Amiga."""
        staged, _pack = self.make("hook")
        write(staged / "S" / "User-Startup", b"; the system's own\n")
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        bbupdate._install_hook(staged, bag)
        body = (staged / "S" / "User-Startup").read_text()
        self.assertIn("Updater", body)
        self.assertIn("; the system's own", body)
        bbupdate._remove_hook(staged)
        self.assertEqual((staged / "S" / "User-Startup").read_text(),
                         "; the system's own\n")
        self.assertFalse((staged / bbupdate.MARKER).exists())

    def test_a_system_with_no_user_startup_does_not_gain_one(self):
        staged, _pack = self.make("nostartup")
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        bbupdate._install_hook(staged, bag)
        self.assertTrue((staged / "S" / "User-Startup").exists())
        bbupdate._remove_hook(staged)
        self.assertFalse((staged / "S" / "User-Startup").exists())

    def test_the_update_is_aimed_at_a_volume_that_is_not_the_booted_one(self):
        """The files moved aside are the operating system itself.

        C/SetPatch is in BoingBag 1's payload, and the machine runs it out of
        the Startup-Sequence long before it reaches the Updater - so clearing
        the volume the emulator boots from stops it booting at all:
        "C:SetPatch: Unknown command", and the run gets no further. The
        machine boots one copy, left whole, and updates another.
        """
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        lines = bbupdate._startup_lines(bag)
        updates = [line for line in lines if "Updater" in line]
        self.assertTrue(updates)
        for line in updates:
            self.assertIn(f'"{bbupdate.TARGET_LABEL}:"', line)
            self.assertNotIn('"SYS:"', line)

    def test_the_build_hands_the_disc_to_the_update(self):
        """The wiring, not just the function that takes it.

        ``apply_locked`` grew a ``disc_image`` argument and the builder was
        never changed to pass it, so every real build sat at "Please insert
        volume AmigaOS3.9 in any drive" until it timed out - while the tests
        went on passing, because they called the function directly and
        supplied the disc themselves. This drives the builder's own path.
        """
        from pistorm_imager.core import builder                    # noqa: PLC0415
        seen = {}

        def remember(bag, archive_root, staged, machine, kickstart, progress,
                     **kwargs):
            seen.update(kwargs)
            return True

        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        packs = Path(tempfile.mkdtemp(prefix="pistorm-wiring-"))
        root = packs / bag.root
        (root / "Locale").mkdir(parents=True)
        (root / "Locale" / "afile").write_bytes(b"x")
        #  A payload that really is locked, so the emulator path is the one
        #  taken; its contents do not matter here.
        (root / bag.locked_payloads[0]).write_bytes(b"PK\x03\x04not a zip")

        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target="/tmp/wiring.img",
            os_cd="/tmp/AmigaOS39.iso", boingbag_archives=["/tmp/pack.lha"],
            boingbags=[bag.key], machine_key="a1200")

        original_report = bbupdate.apply_or_report
        original_locked = boingbag.is_locked
        original_unpack = None
        try:
            from pistorm_imager.core import packages               # noqa: PLC0415
            original_unpack = packages.unpack
            packages.unpack = lambda archive, progress: packs
            bbupdate.apply_or_report = remember
            boingbag.is_locked = lambda archive_root, bag: True
            builder._apply_boingbags(
                config, amigacd.RELEASES_BY_KEY["3.9"],
                Path(tempfile.mkdtemp(prefix="pistorm-staged-")),
                MACHINES_BY_KEY["a1200"],
                __import__("pistorm_imager.core.machines", fromlist=["x"])
                .Accelerator.PISTORM, None, Progress())
        finally:
            bbupdate.apply_or_report = original_report
            boingbag.is_locked = original_locked
            if original_unpack is not None:
                packages.unpack = original_unpack
            shutil.rmtree(packs, ignore_errors=True)

        self.assertEqual(seen.get("disc_image"), "/tmp/AmigaOS39.iso",
                         f"the builder did not hand the disc over: {seen}")

    def test_a_locked_pack_with_no_disc_is_refused_rather_than_attempted(self):
        """Updater asks for the disc first, so a run without one only waits."""
        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        staged = Path(tempfile.mkdtemp(prefix="pistorm-nodisc-"))
        try:
            applied = bbupdate.apply_locked(
                bag, staged, staged, MACHINES_BY_KEY["a1200"],
                __file__,                      # any real file stands in for a ROM
                Progress(), timeout=1, disc_image=None)
            self.assertFalse(applied)
        finally:
            shutil.rmtree(staged, ignore_errors=True)

    def test_the_build_tells_the_emulator_about_the_trapdoor(self):
        """emulate.py exists so the emulated machine matches the real one.

        The update pass was not passing the trapdoor choice, so an A500 ran
        its update with half the chip RAM the finished card will have - the
        very mismatch that module was written to stop.
        """
        from pistorm_imager.core import bootcfg, builder, machines  # noqa: PLC0415
        seen = {}

        def remember(bag, archive_root, staged, machine, kickstart, progress,
                     **kwargs):
            seen.update(kwargs)
            return True

        bag = boingbag.BAGS_BY_KEY["3.9-1"]
        packs = Path(tempfile.mkdtemp(prefix="pistorm-trapdoor-"))
        root = packs / bag.root
        (root / "Locale").mkdir(parents=True)
        (root / "Locale" / "afile").write_bytes(b"x")

        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target="/tmp/trap.img",
            os_cd="/tmp/AmigaOS39.iso", boingbag_archives=["/tmp/pack.lha"],
            boingbags=[bag.key], machine_key="a500",
            boot_options=bootcfg.BootOptions(
                extra_cmdline="move_slow_to_chip"))

        from pistorm_imager.core import packages                   # noqa: PLC0415
        original = (bbupdate.apply_or_report, boingbag.is_locked, packages.unpack)
        try:
            packages.unpack = lambda archive, progress: packs
            bbupdate.apply_or_report = remember
            boingbag.is_locked = lambda archive_root, bag: True
            builder._apply_boingbags(
                config, amigacd.RELEASES_BY_KEY["3.9"],
                Path(tempfile.mkdtemp(prefix="pistorm-trapstage-")),
                MACHINES_BY_KEY["a500"], machines.Accelerator.PISTORM, None,
                Progress())
        finally:
            (bbupdate.apply_or_report, boingbag.is_locked,
             packages.unpack) = original
            shutil.rmtree(packs, ignore_errors=True)

        self.assertTrue(seen.get("trapdoor_to_chip"),
                        f"the trapdoor choice did not reach the run: {seen}")
        #  And the emulated machine really does get the extra chip RAM.
        from pistorm_imager.core import emulate                    # noqa: PLC0415
        machine = MACHINES_BY_KEY["a500"]
        self.assertGreater(emulate.chip_memory_kb(machine, True),
                           emulate.chip_memory_kb(machine, False))

    def test_a_release_that_needs_kickstart_31_is_given_one(self):
        """Detection runs before any CD is named, so it has no release to go
        on and prefers the newest ROM it can see - which for 3.5 and 3.9 is
        the one they refuse."""
        from pistorm_imager.core import kickstart, presets          # noqa: PLC0415

        def rom(version, revision, name):
            return kickstart.RomInfo(Path(name), 524288, version, revision,
                                     f"Kickstart {version}.{revision}",
                                     True, False, False, "", True, "")

        roms = [rom(40, 68, "ks40.68.rom"), rom(47, 96, "ks47.96.rom")]
        #  The fixture bites: with nothing said, the wrong one wins.
        self.assertEqual(presets.best_rom(roms).revision, 96)
        for release in ("3.5", "3.9"):
            self.assertEqual(presets.best_rom(roms, release).revision, 68,
                             f"AmigaOS {release} needs Kickstart 3.1")

    def test_a_confined_emulator_cannot_see_the_usual_places(self):
        """A snap sees neither /tmp nor the hidden parts of the home."""
        self.assertFalse(bbupdate._reachable(Path("/tmp/anything"), Path("/")))
        self.assertFalse(bbupdate._reachable(Path.home() / ".cache" / "x",
                                             Path("/")))
        self.assertTrue(bbupdate._reachable(Path.home() / "Visible" / "x",
                                            Path("/")))


class WhatThePlanSays(unittest.TestCase):
    """The plan is the last thing read before Write, so it must be true."""

    def plan(self, **overrides):
        from pistorm_imager.core import builder, presets           # noqa: PLC0415
        from pistorm_imager.core import machines as m              # noqa: PLC0415
        config = builder.BuildConfig(
            mode=builder.BuildMode.FRESH, target="/tmp/plan.img",
            boot_size=512 * 1024 * 1024, machine_key="a500ecs",
            amiga_partitions=[builder.AmigaPartitionSpec(
                name="DH0", size=None, dostype="PFS3", bootable=True)],
            **overrides)
        return presets.describe_machine_setup(
            config, m.MACHINES_BY_KEY["a500ecs"], m.Display.NATIVE,
            presets.Detected())

    def test_a_cd_install_is_named_rather_than_left_as_a_key(self):
        """"System: cd" was the raw value, for want of a label."""
        said = self.plan(system_source="cd", os_cd="/tmp/AmigaOS39.iso")
        self.assertIn("System: AmigaOS installed from its CD image", said)
        self.assertNotIn("System: cd", said)

    def test_a_cd_fills_the_boot_drive_rather_than_leaving_it_empty(self):
        said = self.plan(system_source="cd", os_cd="/tmp/AmigaOS39.iso")
        self.assertIn("AmigaOS installed from AmigaOS39.iso", said)
        self.assertNotIn("DH0: the rest of the card, PFS3 - left empty", said)
        self.assertNotIn("Nothing will be installed onto the boot drive", said)

    def test_emu68_is_not_promised_when_it_is_not_being_installed(self):
        """The plan said "FAT32 with Emu68" whether or not it was."""
        with_it = self.plan(install_emu68=True)
        self.assertIn("FAT32 with Emu68", with_it)
        without = self.plan(install_emu68=False)
        self.assertNotIn("FAT32 with Emu68", without)
        self.assertIn("without Emu68", without)

    def test_a_missing_kickstart_is_only_a_fault_if_emu68_wants_one(self):
        """With no Emu68 nothing on the card maps a ROM.

        And with Emu68 and no Kickstart file the card still starts: Emu68
        uses the ROM chip in the Amiga, which is how a PiStorm card set up by
        hand with no kick.rom runs. The plan says so rather than calling it a
        card that cannot start.
        """
        self.assertIn("ROM chip in the Amiga",
                      self.plan(install_emu68=True, kickstart_path=""))
        self.assertNotIn("ROM chip in the Amiga",
                         self.plan(install_emu68=False, kickstart_path=""))

    def test_the_plan_names_what_provides_the_processor(self):
        """Naming a PiStorm board on a machine set to an accelerator card
        described hardware that is not there, in the plan's first line."""
        self.assertIn("with PiStorm (classic)",
                      self.plan(accelerator="pistorm").splitlines()[0])
        accelerated = self.plan(accelerator="accelerator",
                                accelerator_cpu="68030").splitlines()[0]
        self.assertIn("an accelerator (MC68030)", accelerated)
        self.assertNotIn("PiStorm", accelerated)
        stock = self.plan(accelerator="stock").splitlines()[0]
        self.assertIn("its own MC68000", stock)
        self.assertNotIn("PiStorm", stock)


class ACardForARealAccelerator(unittest.TestCase):
    """Amiga drives and no Emu68 boot partition.

    A real accelerator with an IDE or SCSI interface reads a Rigid Disk Block
    at block 0 and knows nothing about an MBR, so a card for one carries no
    DOS partition table at all - the RDB is the partition table.
    """

    def config(self, **overrides):
        from pistorm_imager.core import builder                    # noqa: PLC0415
        base = dict(
            mode=builder.BuildMode.FRESH, target="/tmp/ide.img",
            image_size=2 * 1024 * 1024 * 1024,
            amiga_only=True, install_emu68=False,
            amiga_partitions=[builder.AmigaPartitionSpec(
                name="DH0", size=None, dostype="PFS3", bootable=True)])
        base.update(overrides)
        return builder.BuildConfig(**base)

    def test_it_cannot_also_be_a_boot_only_card(self):
        """They are opposite answers to the same question."""
        problems = self.config(boot_only=True).validate()
        self.assertTrue(any("both" in p for p in problems), problems)

    def test_emu68_has_nowhere_to_go_on_one(self):
        problems = self.config(install_emu68=True).validate()
        self.assertTrue(any("boot partition" in p for p in problems), problems)

    def test_it_needs_at_least_one_drive(self):
        problems = self.config(amiga_partitions=[]).validate()
        self.assertTrue(any("at least one drive" in p for p in problems),
                        problems)

    def test_no_room_is_reserved_for_a_boot_partition_that_is_not_there(self):
        """Reserving it left the drives looking too big for the card."""
        from pistorm_imager.core import builder                    # noqa: PLC0415
        drives = [builder.AmigaPartitionSpec(
            name="DH0", size=2 * 1024 * 1024 * 1024, dostype="FFS-INTL",
            bootable=True)]
        #  Exactly the size of the card, which only fits with no boot partition.
        self.assertEqual(self.config(amiga_partitions=drives).validate(), [])
        crowded = self.config(amiga_only=False, install_emu68=True,
                              amiga_partitions=drives).validate()
        self.assertTrue(crowded, "with a boot partition it should not fit")

    def test_emu68_options_are_not_promised_with_nowhere_to_write_them(self):
        """They go in cmdline.txt on the FAT32 partition, which is not there.

        Listing "Emu68 options: vc4.mem=64 vbr_move ..." on a card with no
        boot partition promised settings that were never going to reach the
        machine - the same fault as claiming Emu68 itself would be on it.
        """
        from pistorm_imager.core import bootcfg, machines, presets  # noqa: PLC0415
        options = bootcfg.BootOptions(vc4_mem=64, vbr_move=True)

        def plan(amiga_only):
            config = self.config(amiga_only=amiga_only,
                                 install_emu68=not amiga_only,
                                 boot_options=options)
            return presets.describe_machine_setup(
                config, machines.MACHINES_BY_KEY["a500ecs"],
                machines.Display.NATIVE, presets.Detected())

        #  The fixture bites: with a boot partition they are listed.
        self.assertIn("Emu68 options:", plan(False))
        self.assertNotIn("Emu68 options:", plan(True))

    def test_the_plan_says_there_is_no_boot_partition(self):
        from pistorm_imager.core import presets                    # noqa: PLC0415
        said = presets.describe(self.config(), presets.Detected())
        self.assertIn("No boot partition", said)
        self.assertIn("block 0", said)
        self.assertNotIn("FAT32", said)
        #  And no complaint about a Kickstart, because nothing maps one.
        self.assertNotIn("Kickstart", said)


class AgainstTheRealDiscs(unittest.TestCase):
    """The synthetic shapes above are only worth as much as they resemble.

    These run when the discs are on this machine and skip when they are not,
    the same way the file system tests use the Workbench disks in samples/.
    """

    def disc(self, key):
        path = REAL_DISCS[key]
        if not path.is_file():
            self.skipTest(f"{path.name} is not on this machine")
        return path

    def test_the_real_32_disc_is_recognised_and_complete(self):
        match = amigacd.identify(self.disc("3.2"))
        self.assertEqual(match.release.key, "3.2")
        self.assertTrue(match.usable, match.label)
        self.assertEqual(match.missing, ())
        self.assertGreater(match.files, 4000)

    def test_the_real_32_disc_has_modules_for_every_machine(self):
        match = amigacd.identify(self.disc("3.2"))
        with iso9660.IsoImage.open(match.path) as iso:
            disc = amigacd._Disc(iso)
            modules = [layer for layer in match.release.layers
                       if amigacd.MODEL in layer.source]
            self.assertTrue(modules)
            for machine in MACHINES_BY_KEY.values():
                for layer in modules:
                    found = disc.sources(layer, machine.amiga_model)
                    self.assertTrue(found and disc.holds(layer, found[0]),
                                    f"{machine.key}: {layer.label}")

    def test_the_real_32_disc_installs_with_nothing_left_compressed(self):
        match = amigacd.identify(self.disc("3.2"))
        into = Path(tempfile.mkdtemp(prefix="pistorm-cd32-real-"))
        self.addCleanup(shutil.rmtree, into, ignore_errors=True)
        amigacd.stage(match, into, machine=MACHINES_BY_KEY["a1200"],
                      kickstart_version=40)
        self.assertEqual([p for p in into.rglob("*.Z")], [])
        self.assertIn(b"Startup-Sequence_HardDrive",
                      (into / "S" / "Startup-Sequence").read_bytes())
        self.assertTrue((into / "Libs" / "A1200" / "exec.library").is_file())
        guide = into / "Locale" / "Help" / "english" / "Sys" / "Workbench.guide"
        self.assertTrue(guide.read_bytes().startswith(b"@database"))

    def test_the_real_35_disc_is_recognised_and_complete(self):
        match = amigacd.identify(self.disc("3.5"))
        self.assertEqual(match.release.key, "3.5")
        self.assertTrue(match.usable, match.label)
        self.assertEqual(match.missing, ())
        self.assertGreater(match.files, 1000)

    def test_the_real_39_disc_is_recognised_and_complete(self):
        match = amigacd.identify(self.disc("3.9"))
        self.assertEqual(match.release.key, "3.9")
        self.assertTrue(match.usable, match.label)
        self.assertEqual(match.missing, ())
        self.assertGreater(match.files, 2000)

    def test_the_real_39_disc_needs_rock_ridge_to_read_correctly(self):
        """The disc that proved this mattered."""
        with iso9660.IsoImage.open(self.disc("3.9")) as iso:
            self.assertFalse(iso.joliet)
            names = {e.name for e in
                     iso.listdir(iso.find("OS-Version3.9/Workbench3.9/WBStartup"))}
        self.assertIn("AmiDock", names)
        self.assertNotIn("AMIDOCK", names)

    def test_the_real_35_disc_reads_through_joliet(self):
        with iso9660.IsoImage.open(self.disc("3.5")) as iso:
            self.assertTrue(iso.joliet)
            names = {e.name for e in
                     iso.listdir(iso.find("OS-Version3.5/Workbench/Libs"))}
        self.assertIn("amigaguide.library", names)


if __name__ == "__main__":
    unittest.main()
