"""Making an emulator's AmigaOS installation work on PiStorm hardware.

A system built for Amiberry or WinUAE carries that emulator's drivers.  They are
ordinary Amiga software, so nothing about AmigaOS 3.9, Scalos or a Kickstart ROM
needs to change - but a driver for a graphics card that does not exist on the
target will simply fail to open, leaving Workbench with nowhere to appear.

These fixes are applied automatically during an install.  Each one is reported,
and none of them touch user data: they add drivers, retarget an icon's tool
types, and comment out commands that can only work under an emulator.
"""
from __future__ import annotations

import dataclasses
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

from . import amigainfo, emu68
from .util import HUNK_HEADER, Progress

#  Picasso96 finds its board through the BOARDTYPE tool type of the icon in
#  DEVS:Monitors, and loads LIBS:Picasso96/<BOARDTYPE>.card to drive it.
#  The first four bytes of an ELF executable. An AmigaDOS one starts with
#  the HUNK header 0x000003F3 instead.
ELF_MAGIC = b"\x7fELF"

EMU68_BOARD = "VideoCore"
EMU68_CARD = "VideoCore.card"
EMU68_TOOLS_URL = ("https://github.com/michalsc/Emu68-tools/releases/download/"
                   "v1.1/Emu68-tools.zip")

#  RTG drivers belonging to emulators.  Their presence is harmless but useless;
#  the monitor icon that selects them is what has to be retargeted.
EMULATOR_CARDS = {"uaegfx.card", "picasso96.card"}
EMULATOR_MONITORS = {"uaegfx"}

#  Commands that only exist inside an emulator.  Left in place they produce a
#  failed command and, with a strict FAILAT, can stop the startup sequence.
def _module_loaders() -> set[str]:
    """The commands that load ROM modules, as the catalogue names them."""
    from . import packages                                # noqa: PLC0415
    return {Path(evidence).name.lower() for package in packages.CATALOGUE
            if package.loads_modules for evidence in package.evidence
            if evidence.lower().startswith("c/")}


EMULATOR_COMMANDS = [
    "uae-configuration", "uaequit", "uaectrl", "uae-control",
    "amiberry_", "uaehf", "uaescsi",
    #  WinUAE's Enforcer, which reads the emulator's memory map rather than
    #  an MMU's.
    "winuaeenforcer",
    #  Amiberry's way of starting a program on the Linux host - Chrome, VLC -
    #  from the Amiga side. PiMiga's "Host Run fun" drawer is nothing else.
    "host-run",
]

STARTUP_FILES = ["S/Startup-Sequence", "S/User-Startup"]

#  A dock's settings, as DockBot keeps them in ENVARC: a block per button
#  naming the program it starts.
DOCK_BUTTON = re.compile(rb"(?im)^\s*gadget\s*=\s*dockbutton\s*$")
DOCK_PATH = re.compile(r"(?im)^\s*path\s*=\s*(.+?)\s*$")

#  Workbench keeps the icons it lifts out onto the desktop in this file, one
#  path per line, each written from the volume root with a leading colon. An
#  icon named here is shown on the desktop *instead of* inside its drawer, so
#  taking a line out does not remove anything - it puts the icon back where the
#  file actually lives.
BACKDROP = ".backdrop"

#  WHDLoad runs ExecuteStartup before every game and ExecuteCleanup after it.
#  An emulator installation puts its own tuning there - PiMiga sets the JIT
#  cache and CPU speed through uae-configuration - and on a PiStorm that
#  command does not exist, so every launch runs something that is not there.
#  Matched on the file name, not the path.  A tree copied whole gives
#  "S/WHDLoad.prefs", an overlay of that one file gives "S/WHDLoad.prefs" or
#  just "WHDLoad.prefs" depending on where it is going, and a rule that
#  insisted on one of those spellings silently did nothing for the others.
WHDLOAD_PREFS = ["whdload.prefs"]
#  iGame keeps an absolute path to every slave it knows about.
#  A forced display mode in WHDLoad's preferences.  Harmless under the
#  emulator a donor came from; fatal on a PiStorm, where forcing the mode
#  takes the machine down before the game is reached.
FORCED_MODES = {"pal", "ntsc"}

GAMES_LIST = "gameslist.csv"
#  iGame's list of drawers to scan, one AMIGA:path per line.  It is written
#  from what the donor system had, so it names collections that this card was
#  told to leave out.
GAMES_REPOS = ("repos.prefs", "collections.prefs")
WHDLOAD_HOOKS = ("executestartup", "executecleanup")

#  A saved screen mode points at a specific display board.  Carried over to a
#  machine with no RTG, it opens Workbench on a screen that does not exist;
#  dropping it makes Workbench fall back to a native mode.
SCREENMODE_PREFS = ["prefs/env-archive/sys/screenmode.prefs",
                    "devs/env-archive/sys/screenmode.prefs"]

#  Monitor drivers for the Amiga's own chipset, best first.  AmigaOS ships
#  these in STORAGE:Monitors uninstalled; a system built for an emulator's RTG
#  board often has none of them in DEVS:Monitors, which leaves Prefs offering
#  no native screen mode at all on a machine whose video port is in use.
NATIVE_MONITORS = ["pal", "ntsc"]

#  Which output Workbench opens on comes down to one thing: whether AmigaOS
#  finds a saved screen mode in ENVARC:Sys.  With one there, Workbench opens on
#  the RTG board that mode names; with none, it falls back to a native mode.
#  That makes the choice a matter of moving one file, so it does not have to be
#  settled when the card is written - which matters, because whether the HDMI
#  monitor or the Amiga's own is switched on that day is not a property of the
#  card at all.
#
#  Nothing here is fabricated: the saved mode is whatever the system already
#  had, or whatever the user later saves in Prefs/ScreenMode.  Writing a screen
#  mode from scratch would mean guessing a Picasso96 display ID, and a wrong
#  guess opens Workbench on a screen that does not exist.
SWITCH_STORE = "Storage/PiStorm"
SWITCH_PREFS = "ScreenMode-RTG.prefs"
FIBF_SCRIPT = 0x40          # the "this is a script" protection bit

USE_HDMI_SCRIPT = """\
; Open Workbench on the RTG screen (the Pi's HDMI) from the next boot.
; Written by the PiStorm Imager.  Run it with:
;
;     Execute S:PiStorm-Use-HDMI
;
IF EXISTS SYS:{store}/{prefs}
  Copy >NIL: SYS:{store}/{prefs} TO ENVARC:Sys/screenmode.prefs
  Copy >NIL: SYS:{store}/{prefs} TO ENV:Sys/screenmode.prefs
  Echo "Workbench will open on the RTG screen after a reboot."
  Echo "Make sure the Pi's HDMI output has a monitor on it."
ELSE
  Echo "No RTG screen mode has been saved yet."
  Echo "Open Prefs/ScreenMode, pick a VideoCore mode and choose Save, then"
  Echo "run Execute S:PiStorm-Use-Amiga-Video to stash it."
ENDIF
"""

USE_NATIVE_SCRIPT = """\
; Open Workbench on the Amiga's own video output from the next boot.
; Written by the PiStorm Imager.  Run it with:
;
;     Execute S:PiStorm-Use-Amiga-Video
;
; The RTG screen mode is kept, so switching back to it loses nothing.
;
; Every step is guarded: in an AmigaDOS script a command that fails - deleting
; a file that is not there, making a drawer that already exists - stops the
; whole script at the default FAILAT of 10.
IF EXISTS ENVARC:Sys/screenmode.prefs
  IF NOT EXISTS SYS:{store}
    MakeDir SYS:{store}
  ENDIF
  Copy >NIL: ENVARC:Sys/screenmode.prefs TO SYS:{store}/{prefs}
  Delete >NIL: ENVARC:Sys/screenmode.prefs
ENDIF
IF EXISTS ENV:Sys/screenmode.prefs
  Delete >NIL: ENV:Sys/screenmode.prefs
ENDIF
Echo "Workbench will open on the Amiga's own video output after a reboot."
"""


@dataclasses.dataclass
class Fix:
    kind: str
    detail: str

    def __str__(self) -> str:
        return f"{self.kind}: {self.detail}"


#  The first Emu68 whose RTG driver is published with the release rather than
#  in Emu68-tools - and which refuses the tools' driver. Its release notes:
#  "This version of Emu68 requires VideoCore.card version 1.5 ... not
#  compatible with Emu68 1.0". A 1.1 card given the tools' 1.3 crashed with
#  #80000004 as Picasso96 started.
RELEASE_CARRIES_ITS_CARD = (1, 1)


def videocore_source(emu68_tag: str = "") -> tuple[str, str] | None:
    """Where this build should take the RTG driver from, and what to call it.

    Emu68 publishes ``VideoCore.card`` as a release asset from 1.1 onwards,
    and the two do not mix: 1.1 needs the 1.5 it ships, which 1.0 cannot run,
    and the 1.3 in Emu68-tools crashes 1.1. So the driver follows the Emu68
    the card boots - named by ``emu68_tag``, the setup's own choice, whichever
    way the Emu68 files reached the build. Remembering only a release the
    build downloaded missed a release the window had already prepared, and a
    1.1 card went out with 1.3.

    None when the card boots a 1.1 or later and its release's driver cannot
    be found: no driver at all is better than one that crashes the machine.
    """
    release = emu68.release_in_use()
    if emu68_tag and (release is None or release.tag != emu68_tag):
        try:
            release = next((r for r in emu68.fetch_releases()
                            if r.tag == emu68_tag), release)
        except Exception:                                    # noqa: BLE001
            pass
    tag = emu68_tag or (release.tag if release is not None else "")
    if release is not None and (not emu68_tag or release.tag == emu68_tag):
        asset = next((name for name in release.assets
                      if name.lower() == EMU68_CARD.lower()), None)
        if asset is not None:
            return release.assets[asset][0], f"the Emu68 {release.tag} release"
    if tag and emu68.at_least(tag, RELEASE_CARRIES_ITS_CARD):
        return None
    return EMU68_TOOLS_URL, "the Emu68-tools release"


def fetch_videocore_card(progress: Progress,
                         emu68_tag: str = "") -> bytes | None:
    """Get Emu68's RTG driver, from the cache when we already have it."""
    source = videocore_source(emu68_tag)
    if source is None:
        progress.log(f"Could not obtain {EMU68_CARD} for Emu68 {emu68_tag}: "
                     f"it ships with that release, and the release could not "
                     f"be read. The Emu68-tools copy crashes Emu68 1.1, so "
                     f"none is put on the card.")
        return None
    url, where = source
    cache = emu68.cache_dir() / EMU68_CARD
    #  Remember which release it was taken out of. Cached on existence alone,
    #  a card extracted from Emu68-tools v1.1 would be used for ever, however
    #  the release this build wants changes - the same staleness that had
    #  cards carrying a 2007 WHDLoad while the archive beside it was current.
    note = cache.with_name(cache.name + ".source")
    if cache.exists() and cache.stat().st_size > 0 \
            and note.exists() and note.read_text().strip() == url:
        return cache.read_bytes()
    try:
        if url.lower().endswith(EMU68_CARD.lower()):
            #  A release asset: the driver itself, nothing to unpack.
            data = emu68.download(url, cache.with_suffix(".download"), None,
                                  progress).read_bytes()
        else:
            archive = emu68.cache_dir() / "Emu68-tools.zip"
            emu68.download(url, archive, None, progress)
            with zipfile.ZipFile(archive) as zf:
                member = next((n for n in zf.namelist()
                               if Path(n).name.lower() == EMU68_CARD.lower()), None)
                if member is None:
                    return None
                data = zf.read(member)
        cache.write_bytes(data)
        note.write_text(url + "\n")
        progress.log(f"{EMU68_CARD} taken from {where}")
        return data
    except Exception as error:  # noqa: BLE001 - offline is not fatal
        progress.log(f"Could not obtain {EMU68_CARD}: {error}")
        return None


#  The largest file read as text when repointing paths.  Scripts and
#  settings are kilobytes; anything near this is data, not a script.
TEXT_LIMIT = 1024 * 1024


def repath(text: str, moves: dict[str, str]) -> str:
    """``text`` with each SYS: path into moved software on its own drive.

    ``moves`` maps a landing path - a file or drawer, relative to the drive -
    to the device now holding it.  The longest is tried first, so a drawer
    inside a moved drawer is not taken for its parent.
    """
    for landing in sorted(moves, key=len, reverse=True):
        text = re.sub(
            rf"(?i)\bSYS:({re.escape(landing)})(?=$|[/\s\"';|,)])",
            lambda found, drive=moves[landing]: f"{drive}:{found.group(1)}",
            text)
    return text


class Compatibility:
    """Decides what to skip, rewrite and add while filling a volume."""

    def __init__(self, progress: Progress, enabled: bool = True,
                 rtg: bool = True, native: bool = False,
                 workbench_on_rtg: bool = True,
                 off_desktop: Iterable[str] = (),
                 startup_editor=None):
        self._pending_data: bytes = b""
        self.progress = progress
        #  The Emu68 the card boots, which decides the RTG driver it carries.
        self.emu68_tag = ""
        self.enabled = enabled
        #  Whether the target is being watched on an RTG display at all.  With
        #  no RTG there is nothing to substitute the driver *for*, and the
        #  emulator's graphics setup has to come out rather than be replaced.
        self.rtg = rtg
        #  Whether the Amiga's own video output is also being watched.  Both
        #  can be true at once - RTG on the Pi's HDMI and native screens on a
        #  monitor plugged into the Amiga - and that is not the same as either
        #  one alone.
        self.native = native
        #  Which of the two Workbench itself should open on.
        self.workbench_on_rtg = rtg and (workbench_on_rtg or not native)
        self.fixes: list[Fix] = []
        #  Known-good copies of files, indexed by lower-case name, used when the
        #  source cannot be read.  A drive image served over a loop mount or a
        #  network share does occasionally throw a transient read error, and
        #  quietly omitting a library is far worse than saying so.
        self.spares: dict[str, Path] = {}
        #  Remembered so the replacement monitor can be built from the original.
        self.monitor_file: bytes | None = None
        self.monitor_icon: bytes | None = None
        #  Paths a chosen package is going to install a newer copy of. The
        #  file system here creates files and never overwrites them, so the
        #  first copy on the drive wins - which meant an imported drive's
        #  years-old WHDLoad beat the current release the user had ticked.
        #  Refusing it during the copy leaves the name free for the package.
        self._displace: set[str] = set()
        #  Where the package's own copy of a displaced path is, so the two can
        #  be compared when the drive's copy arrives.
        self._displace_from: dict[str, str] = {}
        self._displaced: list[str] = []
        #  Drawers left out whole, because a newer copy of what they hold is
        #  being installed elsewhere. Reported once each rather than per file.
        #  Keyed on the lower-cased path for matching, valued with the way
        #  it is actually written, so the log names the drawer as the drive
        #  does rather than as this code happens to compare it.
        self._supersede: dict[str, str] = {}
        #  Where the drive's programs are, for default tools.
        self._programs: dict[str, str] = {}
        self._superseded: set[str] = set()
        #  Paths a *better* copy of the same file is going to land on, so the
        #  poorer one is refused wherever it comes from. Unlike ``_displace``
        #  this survives ``stop_displacing``, because the clash it settles is
        #  between two packages, both of which write during the overlay pass.
        self._outranked: dict[str, str] = {}
        #  What has to go into S:Startup-Sequence before Workbench draws its
        #  first icon. A distribution's own boot script is written out by this
        #  pass rather than copied, so the editor never saw it and anything
        #  needing a line there had to be left out - which is why a ClassicWB
        #  card came out with no icon.library able to draw a modern icon.
        self._startup_editor = startup_editor
        #  Icons the user asked to take off the Workbench desktop. The files
        #  stay exactly where they are; only the line naming them here goes.
        self._off_desktop = {str(p).replace("\\", "/").strip("/:").lower()
                             for p in off_desktop}
        self._seen_picasso = False
        self._picasso_expected = False
        self._card_supplied = False
        self._finished = False
        self._finish_classicwb = False
        self._classicwb_startup: bytes = b""
        #  A drive being imported usually has its own S:User-Startup, and this
        #  file system creates files and never overwrites them - so the lines
        #  the chosen packages need could not be added and FBlit, FText and
        #  Birdie went onto the card and were never run. Kept back here and
        #  written out with those lines appended.
        self._want_user_startup = False
        self.kept_user_startup: bytes = b""
        #  Everything the drive's own boot scripts say, kept so that a
        #  package's startup line is not added on top of one already there.
        self.boot_scripts: str = ""
        #  Volume name -> (host folder it is filled from, paths left out), so
        #  a games list can be checked against what will actually be there.
        self.content: dict[str, tuple[Path, tuple[str, ...]]] = {}
        self._listing: dict[Path, dict[str, str]] = {}
        #  Monitor drivers already installed in DEVS:Monitors, and the spare
        #  native ones sitting in STORAGE:Monitors, so a native driver can be
        #  installed if the target needs one and the source has none.
        self._installed_monitors: set[str] = set()
        self._stored_monitors: dict[str, bytes] = {}
        #  A saved RTG screen mode that is being taken out of the way rather
        #  than thrown out, so switching back to it needs no rebuild.
        self._rtg_screenmode: bytes | None = None

    def add_spares(self, folder: str | Path) -> int:
        """Index replacement files that can stand in for unreadable sources."""
        folder = Path(folder)
        if not folder.is_dir():
            return 0
        added = 0
        for path in folder.rglob("*"):
            if path.is_file():
                self.spares.setdefault(path.name.lower(), path)
                added += 1
        return added

    def spare_for(self, relative: str) -> Path | None:
        return self.spares.get(Path(relative).name.lower())

    def note(self, kind: str, detail: str) -> None:
        fix = Fix(kind, detail)
        self.fixes.append(fix)
        self.progress.log(f"  compatibility - {fix}")

    # ------------------------------------------------------------ decisions

    #  ClassicWB installs itself on the Amiga: it copies Commodore's files
    #  off a Workbench floppy, then puts the boot script it carries as
    #  T:Science in place of its installer's own. The files come from the
    #  Workbench disks here, so the rest can be done here too, and the card
    #  boots into the system instead of into an installer asking for a disk.
    CLASSICWB_REAL_STARTUP = "t/science"
    CLASSICWB_INSTALLER = ("s/startup-sequence", "s/activate", "t/science")

    def finish_classicwb_install(self) -> None:
        """Carry out on the card what its installer would do on the Amiga."""
        self._finish_classicwb = True

    @property
    def writes_its_own_startup(self) -> bool:
        """Whether a package needing a boot line has nowhere to put it.

        The distribution's own boot script is written by this pass rather than
        copied, so the editor that inserts lines into a Workbench install never
        saw it, and anything needing a line in S:Startup-Sequence had to be
        left out. On a ClassicWB card that meant no icon.library able to read a
        modern icon - and a modern icon keeps its picture in an appended OS3.5
        colour chunk with the classic image left as a three-pixel stub, so
        every one of them drew as a dot.

        Given the editor, this pass runs the distribution's script through it
        and there is somewhere to put the line after all.
        """
        return self._finish_classicwb and self._startup_editor is None

    def supersede(self, paths: Iterable[str]) -> None:
        """Leave out a drawer holding an older copy of chosen software.

        Different from ``displace``, and deliberately a separate set. A
        displaced path is one exact file the package writes in that same
        place, so the match is exact and a drawer of the same name is still
        merged into - that is what lets MUI's overlay add to ClassicWB's own
        System/MUI rather than replace it.

        This is the other case: the distribution carries its own copy of the
        same program somewhere else entirely, under its own name. ClassicWB
        keeps SysInfo 3.24 from 1993 in Tools/SysInfo while the package
        installs 4.4 into Utilities/SysInfo, so both land and only one is
        ever opened. Superseding takes the whole drawer, contents and all,
        which is why it is only ever given drawers that hold one program and
        nothing else - a judgement made per package and checked against a
        real distribution, never guessed from a name.
        """
        for path in paths:
            tidy = path.replace("\\", "/").strip("/")
            self._supersede.setdefault(tidy.lower(), tidy)

    def outrank(self, paths: dict[str, str]) -> None:
        """Refuse these paths; a newer copy of each is coming from elsewhere.

        Two packages can carry the same library, and which one landed used to
        be decided by nothing better than the order of the catalogue: the
        first to write it won, and the second was skipped with one line in an
        hour-long log. NewInstaller bundles ``identify.library`` and is listed
        before the identify package, so a card came out with NewInstaller's
        copy and the one the user actually chose was left out.

        ``paths`` maps the path being refused to a short reason, so the log
        can say which copy won and why rather than that something was skipped.
        """
        for path, why in paths.items():
            self._outranked[path.replace("\\", "/").strip("/").lower()] = why

    def displace(self, paths: Iterable[str] | dict[str, str | None]) -> None:
        """Refuse these paths while copying, so a package can supply them.

        Only ever called with paths a package has already fetched, so a
        failed download cannot leave the card without the file it refused.
        Given as a mapping, each path names the package's own copy, and the
        drive's copy is kept after all where it is provably the newer one.
        """
        sources = paths if isinstance(paths, dict) else dict.fromkeys(paths)
        for path, source in sources.items():
            posix = path.replace("\\", "/").strip("/").lower()
            self._displace.add(posix)
            if source:
                self._displace_from[posix] = source

    def keep_user_startup(self) -> None:
        """Hold back the drive's S:User-Startup so it can be added to."""
        self._want_user_startup = True

    def superseded_drawers(self) -> list[str]:
        """Which drawers were actually left out, as the drive spells them."""
        return sorted(self._supersede[key] for key in self._superseded)

    def skip_drawer(self, relative: str) -> bool:
        """Whether a *drawer* should not be created on the target at all.

        Only the superseded set, never the displaced one, and the difference
        matters: a drawer overlay puts its destination in the displaced set
        purely to claim the name against a *file* - ClassicWB keeps Visage as
        a file where a drawer is wanted - and must still merge into a drawer
        of that name. Asking the displaced set here would have stopped
        System/MUI being created and taken ClassicWB's whole MUI with it.

        Without this the files inside a superseded drawer were skipped one by
        one and the drawer itself was still made, so a card carried an empty
        Tools/SysInfo with its icon still on the desktop.
        """
        posix = relative.replace("\\", "/").strip("/").lower()
        return any(posix == drawer or posix.startswith(drawer + "/")
                   for drawer in self._supersede)

    def _system_is_newer(self, posix: str) -> bool:
        """Whether the copy being offered beats the package's, by version.

        Only when both carry a version and the system's is strictly greater.
        A package's copy replaces the system's by default - that is what
        ticking it asks for - but not with an older release of the same file:
        AmigaOS 3.2 carries datatypes and classes newer than any package
        here, and putting the package's over them would be a downgrade made in
        the user's name.
        """
        source = self._displace_from.get(posix)
        data = self._pending_data
        if not source:
            return False
        from .content import version_of                     # noqa: PLC0415
        try:
            mine = Path(source).read_bytes()
        except OSError:
            return False
        ours, theirs = version_of(mine), version_of(data)
        if theirs is None:
            return False
        if ours is not None:
            return theirs > ours
        #  A program, library or datatype descriptor of the package's that
        #  states no version cannot be shown to be newer than one that does:
        #  akGIF's descriptor has none, and put over AmigaOS 3.2's GIF 47.1 it
        #  would hand GIFs to a 2008 class. Text - a script, a prefs file -
        #  says nothing about age either way, and is still replaced.
        return mine[:4] == HUNK_HEADER or (
            mine[:4] == b"FORM" and mine[8:12] == b"DTYP")

    def stop_displacing(self) -> None:
        """The copying is over; the packages may now write their own files.

        Displacing is a rule about *filling* a drive: it refuses a path so
        that the package which claimed it can have the name. The package's
        own files go on through the same pass, so leaving this switched on
        refused those too - and the file landed nowhere at all. Whole drawers
        were unaffected, which is what made it look like a packaging problem
        rather than this.

        Superseding is the same rule one drawer wider, and it had the same
        fault: removing ClassicWB's own older iGame so the chosen one could
        take its place then refused the chosen one as well, because it lands
        in the drawer that was being emptied. The card came out with
        Programs/iGame holding an icon and nothing else. Both sets stop here,
        for the same reason and at the same moment.
        """
        self._displace.clear()
        self._displace_from.clear()
        self._supersede.clear()

    def skip(self, relative: str, *, named: bool = False) -> bool:
        """True when a file should not be copied to the target at all.

        ``named`` marks a file a package installs under its own name, from
        its own ``items`` - as opposed to one that merely happens to sit
        inside an archive being merged. Only the second kind can be outranked
        by a better copy, because the first kind *is* the better copy: an
        earlier attempt refused by path alone refused the winner too, and the
        file landed nowhere at all. That is the same fault ``stop_displacing``
        exists to avoid, arrived at from a different direction.
        """
        #  Checked before `enabled`, because this is not a compatibility fix
        #  at all: it is the user's own choice of software, and it has to
        #  hold whether or not the compatibility pass is switched on.
        posix = relative.replace("\\", "/").strip("/").lower()
        why = None if named else self._outranked.get(posix)
        if why is not None:
            self.note("removed", f"{relative} ({why})")
            return True
        for drawer in self._supersede:
            #  ...and the drawer's own icon with it. Left behind, it stays on
            #  Workbench and opens an empty window, which is worse than
            #  having done nothing at all.
            if (posix == drawer or posix.startswith(drawer + "/")
                    or posix == drawer + ".info"):
                if drawer not in self._superseded:
                    self._superseded.add(drawer)
                    #  Chosen on the Software step, for one of several
                    #  reasons - an older copy, or something only an
                    #  emulator can run - so the log does not guess which.
                    self.note("removed",
                              f"{self._supersede[drawer]} left out whole, "
                              f"as chosen on the Software step")
                return True
        if posix in self._displace and self._system_is_newer(posix):
            self.note("kept",
                      f"{relative} (the system's own copy is newer than the "
                      f"one in the package you chose)")
            return False
        if posix in self._displace:
            self._displaced.append(relative)
            self.note("replaced",
                      f"{relative} (the newer copy you chose is installed "
                      f"instead)")
            return True
        if not self.enabled:
            return False
        #  A binary for another processor cannot run here and has no business
        #  on the card. AmigaOS 3.1 loads HUNK executables; an ELF is a
        #  PowerPC, AROS or OS4 build, and several archives ship one beside
        #  the 68k version - iGame carries iGame.OS4 and iGame.MOS, and
        #  Directory Opus 4.18.22 turned out to be *only* the OS4 port, which
        #  went onto every card and could never have started.
        if self._pending_data[:4] == ELF_MAGIC:
            self.note("removed", f"{relative} (built for another processor; "
                                 f"this machine runs 68k code)")
            return True
        name = Path(relative).name
        parent = Path(relative).parent.name.lower()
        if parent == "picasso96" and name.lower() in EMULATOR_CARDS:
            self.note("removed", f"{relative} (an emulator's RTG driver)")
            return True
        if parent == "monitors" and name.lower() in EMULATOR_MONITORS:
            if self.rtg:
                #  Keep the bytes: the replacement monitor is the same loader.
                self.monitor_file = self._pending_data
                self.note("replaced", f"{relative} -> Devs/Monitors/{EMU68_BOARD}")
            else:
                self.note("removed", f"{relative} (this machine has no RTG)")
            return True
        if parent == "monitors" and name.lower().endswith(".info") \
                and name[:-len(".info")].lower() in EMULATOR_MONITORS:
            if self.rtg:
                self.monitor_icon = self._pending_data
            return True
        if self._want_user_startup \
                and relative.replace("\\", "/").lower() == "s/user-startup":
            #  Refused so the name is free; the build writes it back with the
            #  packages' own lines after it.
            self.kept_user_startup = self._pending_data
            self.note("edited", f"{relative} (kept, with the lines your "
                                f"software needs added after it)")
            return True
        if self._finish_classicwb:
            here = relative.replace("\\", "/").lower()
            if here == self.CLASSICWB_REAL_STARTUP:
                #  Kept back and written out as the boot script below.
                self._classicwb_startup = self._pending_data
                return True
            if here in self.CLASSICWB_INSTALLER:
                self.note("removed", f"{relative} (its installer, carried out "
                                     f"here instead)")
                return True
        if Path(relative).name.lower() == GAMES_LIST:
            #  iGame's list holds an absolute path to every slave, written on
            #  somebody else's machine. Editing it to match this card was
            #  half-guessing at another program's data; iGame builds the list
            #  itself from what is actually here, which cannot be wrong.
            self.note("removed",
                      f"{relative} (iGame builds its own from the card - "
                      f"Collections > Scan Collection, once)")
            return True
        if not self.workbench_on_rtg \
                and relative.replace("\\", "/").lower() in SCREENMODE_PREFS:
            if self.rtg:
                #  RTG is still in use, so this mode is worth keeping: it is
                #  stashed rather than dropped, and the switcher puts it back.
                self._rtg_screenmode = self._pending_data
                self.note("moved", f"{relative} -> {SWITCH_STORE}/"
                                   f"{SWITCH_PREFS} (Workbench is to open on "
                                   f"the Amiga's own video output)")
            else:
                self.note("removed", f"{relative} (a saved RTG screen mode "
                                     f"would open Workbench where you cannot "
                                     f"see it)")
            return True
        return False

    def relocate(self, moves: dict[str, str]) -> None:
        """Point SYS: paths at the drives software was moved to.

        ``moves`` maps where each moved file or drawer lands, relative to the
        drive, to the device it is on.  Not a compatibility rule: a path left
        naming SYS: names nothing, so this is done whether the pass is on or
        not.
        """
        self._moves = dict(moves)

    def offer(self, relative: str, data: bytes) -> bytes:
        """Called with each file's contents; may rewrite it."""
        if getattr(self, "_moves", None) and b"sys:" in data.lower():
            data = self._relocated(relative, data)
        #  The lines that have to run before IPrefs, in whatever boot script
        #  the drive is filled with - a CD install, PiMiga, an imported drive
        #  - not only one the floppy install writes.  Like the relocation,
        #  not a compatibility fix: without them LoadModule never runs.
        if self._startup_editor is not None:
            data = self._startup_editor.offer(relative, data)
        self._pending_data = data
        if not self.enabled:
            return data
        parts = relative.replace("\\", "/").lower().split("/")
        if len(parts) >= 2 and parts[-2] == "monitors":
            name = parts[-1]
            if len(parts) >= 3 and parts[-3] == "devs" \
                    and not name.endswith(".info"):
                self._installed_monitors.add(name)
            elif len(parts) >= 3 and parts[-3] == "storage" \
                    and name.removesuffix(".info") in NATIVE_MONITORS:
                self._stored_monitors[name] = data
        if relative.replace("\\", "/").lower().startswith("libs/picasso96/"):
            self._seen_picasso = True
        posix = relative.replace("\\", "/")
        if any(posix.lower() == f.lower() for f in STARTUP_FILES) \
                or posix.lower() in (self.CLASSICWB_REAL_STARTUP,
                                     "s/assign-startup"):
            #  Remembered whether or not the file is kept. The distribution's
            #  real boot script is not S:Startup-Sequence at all - that is
            #  its installer - but T:Science, which its installer renames
            #  into place. Looking in the obvious file found the installer,
            #  which starts nothing, so nothing was ever recognised as
            #  already running.
            self.boot_scripts += "\n" + data.decode("latin-1", "replace")
        if any(posix.lower() == f.lower() for f in STARTUP_FILES):
            return self._clean_startup(posix, data)
        if posix.lower() == BACKDROP:
            return self._clean_backdrop(posix, data)
        if parts[:-1] == ["prefs", "env-archive"] and DOCK_BUTTON.search(data):
            return self._clean_dock(posix, data)
        if parts[-1].startswith("def_") and parts[-1].endswith(".info"):
            return self._point_at_a_real_tool(posix, data)
        if len(parts) >= 2 and parts[-2] == "wbstartup" \
                and parts[-1].endswith(".info"):
            return self._starts_without_waiting(posix, data)
        name = Path(posix).name.lower()
        if name in WHDLOAD_PREFS:
            return self._clean_whdload_prefs(posix, data)
        if name in GAMES_REPOS:
            return self._filter_repositories(posix, data)
        return data

    def _relocated(self, relative: str, data: bytes) -> bytes:
        """``data`` with its SYS: paths into moved software repointed.

        Only where a path is a string of its own: an icon's default tool and
        tool types, and text.  A program is never edited - a path inside one
        is a fixed-length string, and a longer device name would overwrite
        whatever follows it.
        """
        def moved(text: str) -> str:
            return repath(text, self._moves)

        if relative.lower().endswith(".info"):
            try:
                fixed = data
                tool = amigainfo.read_default_tool(data)
                if tool and moved(tool) != tool:
                    fixed = amigainfo.set_default_tool(fixed, moved(tool))
                for entry in amigainfo.read_tooltypes(data):
                    key, equals, value = entry.partition("=")
                    if equals and moved(value) != value:
                        fixed = amigainfo.set_tooltype(fixed, key,
                                                       moved(value))
            except amigainfo.InfoError:
                return data
        elif b"\0" in data or len(data) > TEXT_LIMIT:
            return data
        else:
            fixed = moved(data.decode("latin-1")).encode("latin-1")
        if fixed != data:
            self.note("edited", f"{relative}: points at the drive its "
                                f"software was put on")
        return fixed

    # -------------------------------------------------- iGame's games list

    def _resolve(self, root: Path, relative: str) -> bool:
        """Whether ``relative`` exists under ``root``, ignoring case.

        The list was written on a case-insensitive Amiga volume and is being
        checked against a Linux tree, where "WHDLoad" and "WHDLOAD" are two
        different directories.  Listings are cached because a games list runs
        to thousands of lines through the same few drawers.
        """
        here = root
        for part in [p for p in relative.split("/") if p]:
            names = self._listing.get(here)
            if names is None:
                try:
                    names = {entry.name.lower(): entry.name
                             for entry in here.iterdir()}
                except OSError:
                    names = {}
                self._listing[here] = names
            actual = names.get(part.lower())
            if actual is None:
                return False
            here = here / actual
        return True

    def _on_the_card(self, amiga_path: str) -> bool | None:
        """Whether an AMIGA:path/file will be on the finished card.

        None when it cannot be judged - a volume nothing here fills - in which
        case the entry is kept, because dropping what we cannot check would
        be worse than leaving it.
        """
        volume, _, rest = amiga_path.partition(":")
        known = self.content.get(volume.strip().upper())
        if known is None or not rest:
            return None
        root, excludes = known
        lowered = rest.lower().lstrip("/")
        for skip in excludes:
            skip = skip.replace("\\", "/").strip("/").lower()
            if skip and (lowered == skip or lowered.startswith(skip + "/")):
                return False
        return self._resolve(root, rest)

    def _filter_repositories(self, relative: str, data: bytes) -> bytes:
        """Drop the drawers iGame is told to scan that will not be there.

        Filtering the games list was only half of it.  iGame also keeps the
        list of drawers it scans, and that still named every collection the
        donor had - including the ones this card was told to leave out.  So a
        card with the AGA games excluded still sent iGame looking through
        Games:WHDLOAD/AGA/, which does not exist on it.
        """
        if not self.content:
            return data
        out: list[str] = []
        dropped: list[str] = []
        for line in data.decode("latin-1").splitlines(keepends=True):
            path = line.strip()
            #  A collections list names each list in a [section].
            if not path or path.startswith((";", "[")):
                out.append(line)
                continue
            if self._on_the_card(path) is False:
                dropped.append(path)
                continue
            out.append(line)
        if dropped:
            self.note("edited",
                      f"{relative}: dropped {len(dropped)} repository that "
                      f"will not be on the card ("
                      + ", ".join(sorted(dropped)) + ")")
        return "".join(out).encode("latin-1")

    def knows_where(self, programs: dict[str, str]) -> None:
        """Tell the pass where the drive's programs are, by name."""
        self._programs = dict(programs)

    def _point_at_a_real_tool(self, relative: str, data: bytes) -> bytes:
        """Give a default icon's tool the path it needs to be found.

        Workbench runs the tool an icon names, and a bare name with no path
        in front of it is not looked up the way a shell looks one up.
        ClassicWB's def_project.info - the icon every file falls back on -
        names simply "MultiView", so double-clicking a file found nothing,
        while def_view.info beside it says SYS:Utilities/MultiView and works.

        Only a bare name, and only one this drive really has: a tool already
        carrying a path is left exactly alone, and a name nothing answers to
        is left alone too rather than guessed at.
        """
        if not getattr(self, "_programs", None):
            return data
        try:
            tool = amigainfo.read_default_tool(data)
        except amigainfo.InfoError:
            return data
        if not tool or ":" in tool or "/" in tool:
            return data
        found = self._programs.get(tool.lower())
        if not found:
            return data
        try:
            fixed = amigainfo.set_default_tool(data, found)
        except amigainfo.InfoError:
            return data
        self.note("edited", f"{relative}: opens with {found} rather than "
                            f"{tool!r}, which Workbench cannot find")
        return fixed

    def _starts_without_waiting(self, relative: str, data: bytes) -> bytes:
        """Give a WBStartup icon DONOTWAIT, so the boot does not stop on it.

        Workbench runs the *icons* in WBStartup, not the files, and it waits
        for each program to exit unless its icon says DONOTWAIT. A commodity
        never exits, so an icon without it stops the boot there - and the two
        failures are opposite ends of the same mistake:

        - a program with **no icon** is never started at all. DefIcons,
          FullPalette and MagicMenu were all copied in without theirs, so
          every card this tool has built carried three programs that could
          not run. The colour icons DefIcons draws were the visible half of
          that.
        - a program **with** an icon and no DONOTWAIT hangs the machine on the
          Workbench screen. FullPalette's own icon, as shipped, has no
          DONOTWAIT, so supplying it without this rule would have turned
          three inert programs into a card that does not finish booting.

        So the icons come with the programs now, and every one of them is
        checked here rather than trusted - including any package added later,
        and any icon a drive being imported already had.
        """
        try:
            entries = amigainfo.read_tooltypes(data)
        except amigainfo.InfoError:
            #  Not an icon this code understands. Leaving it alone is right:
            #  it is no worse than it was, and guessing at the format is how
            #  a working icon gets broken.
            return data
        if any(entry.strip("() ").upper() == "DONOTWAIT" for entry in entries):
            return data
        self.note("edited", f"{relative}: added DONOTWAIT, without which "
                            f"Workbench waits for it and the boot stops")
        return amigainfo.write_tooltypes(data, ["DONOTWAIT"] + entries)

    def _clean_whdload_prefs(self, relative: str, data: bytes) -> bytes:
        """Take out what an emulator put in this file and a PiStorm cannot use.

        Two things.  The hooks that shell out to the emulator's own control
        program, which a PiStorm has not got - and the forced display mode.

        The second was found the hard way.  A donor's preferences carry
        "PAL", which asks WHDLoad to force that mode before handing over, and
        on a PiStorm every single game died on the spot: a yellow screen -
        a CPU exception with no operating system left to draw a Guru - then
        black, then nothing.  Not one game ran, on any card this tool has
        ever built.

        It took bisecting a card down to Workbench and WHDLoad alone to find
        it, because everything else pointed elsewhere: the same game runs off
        Commodore's own floppy, the files on the card are byte-identical to
        the source, and it fails the same way on FFS and PFS3, on a 68020 and
        a 68040.  The one difference that survived every elimination was this
        file, and within it this line.

        Left out, WHDLoad uses the mode the machine is already in, which is
        what it does on a bare install and is right on hardware whose display
        the user has already chosen.
        """
        out: list[str] = []
        hooks = modes = 0
        for line in data.decode("latin-1").splitlines(keepends=True):
            stripped = line.strip().lower()
            key, _, value = stripped.partition("=")
            if stripped.startswith(";"):
                out.append(line)
            elif (key.strip() in WHDLOAD_HOOKS
                    and any(name in value for name in EMULATOR_COMMANDS)):
                out.append(";" + line)
                hooks += 1
            elif stripped.split(";")[0].strip() in FORCED_MODES:
                out.append(";" + line)
                modes += 1
            else:
                out.append(line)
        if hooks:
            self.note("edited",
                      f"{relative}: commented out {hooks} WHDLoad hook"
                      f"{'s' if hooks != 1 else ''} that call an emulator's "
                      f"control program, which a PiStorm has not got")
        if modes:
            self.note("edited",
                      f"{relative}: stopped WHDLoad forcing a display mode, "
                      f"which kills every game on a PiStorm before it starts")
        return "".join(out).encode("latin-1")

    def _clean_backdrop(self, relative: str, data: bytes) -> bytes:
        """Take icons off the Workbench desktop, without removing anything.

        Two reasons a line goes. One the user chose - an icon they would rather
        find in its own drawer, which is where taking the line out puts it. The
        other is not a choice at all: a line naming something this build leaves
        out points at an icon that will not be there, and Workbench is being
        told to put a missing file on the desktop.
        """
        out: list[str] = []
        dropped: list[str] = []
        for line in data.decode("latin-1").splitlines():
            named = line.strip().lstrip(":").replace("\\", "/").strip("/")
            low = named.lower()
            if not named:
                continue
            if low in self._off_desktop:
                dropped.append(f"{named} (kept where it is)")
                continue
            if any(low == drawer or low.startswith(drawer + "/")
                   for drawer in self._supersede):
                dropped.append(f"{named} (being left off this card)")
                continue
            out.append(line)
        if dropped:
            self.note("edited", f"{relative}: took {len(dropped)} icon"
                                f"{'s' if len(dropped) != 1 else ''} off the "
                                f"Workbench desktop - "
                                + "; ".join(dropped))
        return ("\n".join(out) + "\n").encode("latin-1") if out else b""

    def _clean_dock(self, relative: str, data: bytes) -> bytes:
        """Take a dock's buttons off for programs this build leaves out.

        DockBot keeps its buttons as ``begin`` ... ``end`` blocks, each with
        the ``path=`` it starts. PiMiga's dock opens with Firefox and
        Chromium, which start programs on the emulator's Linux host; with
        those left off the card, the buttons would start nothing.
        """
        lines = data.decode("latin-1").splitlines(keepends=True)
        out: list[str] = []
        dropped: list[str] = []
        block: list[str] = []
        depth = 0
        for line in lines:
            word = line.strip().lower()
            if word == "begin":
                depth += 1
            if depth >= 2:
                block.append(line)
                if word == "end":
                    depth -= 1
                    found = DOCK_PATH.search("".join(block))
                    named = found.group(1).split(":", 1)[-1].strip("/") \
                        if found else ""
                    low = named.lower()
                    if named and any(low == drawer
                                     or low.startswith(drawer + "/")
                                     for drawer in self._supersede):
                        dropped.append(named)
                    else:
                        out += block
                    block = []
                continue
            if word == "end":
                depth -= 1
            out.append(line)
        if dropped:
            self.note("edited", f"{relative}: took {len(dropped)} button"
                                f"{'s' if len(dropped) != 1 else ''} off the "
                                f"dock for what this card leaves out - "
                                + "; ".join(dropped))
        return "".join(out).encode("latin-1")

    def _clean_startup(self, relative: str, data: bytes) -> bytes:
        text = data.decode("latin-1")
        out: list[str] = []
        changed = guarded = 0
        for line in text.splitlines(keepends=True):
            stripped = line.strip().lower()
            command = stripped.lstrip(";").strip()
            if command and not stripped.startswith(";") and \
                    any(command.startswith(name) or f"/{name}" in command
                        for name in EMULATOR_COMMANDS):
                out.append("; [PiStorm] " + line)
                changed += 1
            elif stripped.split()[:1] and \
                    stripped.split()[0].rsplit(":", 1)[-1].rsplit("/", 1)[-1] \
                    in _module_loaders() \
                    and not (out and out[-1].strip().lower() == "failat 21"):
                #  A module already in the Kickstart, newer, makes LoadModule
                #  fail - and a failed command ends the boot at a Shell
                #  prompt. PiMiga's first line names its own workbench.library,
                #  and on a 3.2 ROM that was the whole of its boot.
                indent = line[:len(line) - len(line.lstrip())]
                out += [f"{indent}FailAt 21\n", line if line.endswith("\n")
                        else line + "\n", f"{indent}FailAt 10\n"]
                guarded += 1
            else:
                out.append(line)
        if changed:
            self.note("edited", f"{relative}: commented out {changed} "
                                f"emulator-only command"
                                f"{'s' if changed != 1 else ''}")
        if guarded:
            self.note("edited", f"{relative}: LoadModule can no longer stop "
                                f"the boot, where the Kickstart already has "
                                f"newer modules than the ones it names")
        return "".join(out).encode("latin-1")

    # ----------------------------------------------------------- extra files

    #  A volume is filled from many trees - the floppies, then a package at a
    #  time - and this used to run after each of them.  It decided what to do
    #  about the graphics driver after the first, which on a card with any
    #  software on it is WHDLoad, several overlays before Picasso96 arrives:
    #  so a card that had Picasso96 installed was told it had none.  The
    #  builder calls it once now, on the system volume, when it is full.
    finish_with_each_tree = False

    def finish(self, target, progress: Progress) -> None:
        """Add whatever drivers the target's displays need to a filled volume.

        Called once, by the builder, when the volume is full. It guards itself
        as well, because everything here writes a file and writing the same
        script twice is not harmless - it ends the build.
        """
        if self._finished:
            return
        self._finished = True
        if self._classicwb_startup:
            folder = target.makedirs("S")
            body = self._classicwb_startup
            #  The same edit a Workbench install gets, on the script the
            #  distribution brought. Its own boot script has the anchor the
            #  editor looks for - C:IPrefs - and the line it inserts is
            #  guarded on both C:LoadModule and LIBS:icon.library and uses
            #  AUTO, so a card whose modules do not survive the soft reset
            #  carries on rather than looping.
            if self._startup_editor is not None:
                try:
                    body = self._startup_editor.offer("S/Startup-Sequence",
                                                      body)
                except Exception as error:            # noqa: BLE001 - a boot
                    #  script that cannot be edited is written as it came,
                    #  which is what happened before this existed.
                    progress.log(f"  compatibility - could not add the "
                                 f"soft-kick line: {error}")
                    body = self._classicwb_startup
            target.write_file(folder, "Startup-Sequence", body,
                              check_existing=False)
            self.note("added", "S/Startup-Sequence from the one the "
                               "distribution carries, so the card boots into "
                               "the system rather than into its installer")
        if self.enabled and self.native:
            self._install_native_monitor(target)
        if self.enabled and self.rtg and self.native:
            self._install_display_switch(target)
        self._finish_rtg(target, progress)

    def _install_display_switch(self, target) -> None:
        """Let the display be changed on the Amiga, without rebuilding the card.

        Which monitor is switched on today is not something the card can know,
        so with both outputs wired the answer is not fixed at build time: two
        scripts move the saved screen mode in and out of ENVARC:Sys, which is
        the whole of what decides where Workbench opens.
        """
        if self._rtg_screenmode is not None:
            store = target.makedirs(SWITCH_STORE)
            target.write_file(store, SWITCH_PREFS, self._rtg_screenmode,
                              check_existing=False)
            self.note("added", f"{SWITCH_STORE}/{SWITCH_PREFS} (the RTG screen "
                               f"mode, kept so it can be switched back on)")
        scripts = target.makedirs("S")
        written = []
        for name, text in (("PiStorm-Use-HDMI", USE_HDMI_SCRIPT),
                           ("PiStorm-Use-Amiga-Video", USE_NATIVE_SCRIPT)):
            #  A drive being imported may already carry these - a card built
            #  by this tool once before, for instance. Writing over one is not
            #  possible here and raising would end the whole build at its last
            #  step, an hour in, over a script that is already correct.
            #  Asked of the volume when it can answer; a writer that cannot
            #  is one of the test doubles, and falls back to the write itself
            #  refusing a duplicate.
            here = getattr(target, "_entry_exists", None)
            if here is not None and here(scripts, name) is not None:
                self.note("kept", f"S/{name} (the drive already has one)")
                continue
            body = text.format(store=SWITCH_STORE, prefs=SWITCH_PREFS)
            target.write_file(scripts, name, body.encode("latin-1"),
                              protect=FIBF_SCRIPT, check_existing=True)
            written.append(name)
        if written:
            self.note("added", "S/" + " and S/".join(written)
                      + " (move Workbench between the two outputs, then "
                        "reboot)")

    def _install_native_monitor(self, target) -> None:
        """Make sure native screen modes can be chosen at all.

        A system built around an emulator's RTG board frequently has nothing in
        DEVS:Monitors but that board.  On a machine whose own video output is
        being watched that leaves Prefs with no native mode to offer, so the
        uninstalled copy AmigaOS ships in STORAGE:Monitors is installed.
        """
        if any(name in NATIVE_MONITORS for name in self._installed_monitors):
            return
        pick = next((n for n in NATIVE_MONITORS if n in self._stored_monitors),
                    None)
        if pick is None:
            if self._stored_monitors or self._installed_monitors:
                self.note("note", "no native monitor driver was available to "
                                  "install; Workbench will use the default "
                                  "screen mode only")
            return
        monitors = target.makedirs("Devs/Monitors")
        proper = pick.upper() if pick in ("pal", "ntsc") else pick.capitalize()
        target.write_file(monitors, proper, self._stored_monitors[pick],
                          check_existing=False)
        icon = self._stored_monitors.get(pick + ".info")
        if icon is not None:
            target.write_file(monitors, proper + ".info", icon,
                              check_existing=False)
        self.note("added", f"Devs/Monitors/{proper} (from Storage, so native "
                           f"screen modes can be chosen)")

    def expect_picasso(self) -> None:
        """Say that a package will install Picasso96, whatever the copy sees.

        Recognising it by path only works when it arrives inside a tree that
        names it - importing somebody's whole System drive does. A package
        overlay is a plain directory copied *to* Libs/Picasso96, and the paths
        offered here are relative to the source, so nothing in them says
        Picasso96 at all: a card that had it installed was told it had none,
        and went out without the graphics driver a PiStorm needs.
        """
        self._picasso_expected = True

    def expect_card(self) -> None:
        """Say that a package puts the RTG driver on the card itself.

        The driver that follows the Emu68 release is then not written over
        it: the one that was asked for by name is the one that stays.
        """
        self._card_supplied = True

    @property
    def _picasso_installed(self) -> bool:
        return self._seen_picasso or self._picasso_expected

    def _finish_rtg(self, target, progress: Progress) -> None:
        if not self.enabled or not self._picasso_installed:
            if self.enabled:
                progress.log("  compatibility - no Picasso96 install found; "
                             "leaving graphics setup alone")
            return
        if not self.rtg:
            self.note("note", "no RTG display, so the emulator's graphics "
                              "driver was removed rather than replaced")
            return

        if self._card_supplied:
            self.note("note", f"{EMU68_CARD} was chosen as a package, so "
                              "the one for the Emu68 release is not added")
        else:
            card = fetch_videocore_card(progress, self.emu68_tag)
            if card is None:
                progress.log("  compatibility - WARNING: could not add "
                             f"{EMU68_CARD}; RTG will not work until it is "
                             "installed by hand")
                return

            libs = target.makedirs("Libs/Picasso96")
            target.write_file(libs, EMU68_CARD, card, check_existing=False)
            self.note("added",
                      f"Libs/Picasso96/{EMU68_CARD} ({len(card)} bytes)")

        if self._picasso_expected:
            #  Picasso96 was chosen as a package, so it brings its own
            #  monitor, settings and API library, and its icon is stamped with
            #  BOARDTYPE so it drives Emu68's board rather than guessing at
            #  one. Nothing to adapt, and nothing missing - which is the point
            #  of installing it from its own archive rather than from whatever
            #  the source drive had.
            #
            #  A monitor made out of the donor's is deliberately NOT written
            #  beside it, even when there is one to make. Both would name this
            #  same board, S:Startup-Sequence runs everything in DEVS:Monitors,
            #  and the second would be bringing up a board that is already up.
            #  One board, one monitor.
            self.note("note", "Picasso96 supplies its own monitor and "
                              f"settings, with {EMU68_CARD} as the board")
        elif self.monitor_file:
            monitors = target.makedirs("Devs/Monitors")
            target.write_file(monitors, EMU68_BOARD, self.monitor_file,
                              check_existing=False)
            if self.monitor_icon:
                try:
                    icon = amigainfo.set_tooltype(self.monitor_icon,
                                                  "BOARDTYPE", EMU68_BOARD)
                except Exception as error:  # noqa: BLE001 - an odd icon is not
                    #  worth failing a whole card for; copy it across unchanged
                    #  and say so, so the user can set BOARDTYPE by hand.
                    progress.log(f"  compatibility - could not retarget the "
                                 f"monitor icon: {error}")
                    icon = self.monitor_icon
                target.write_file(monitors, EMU68_BOARD + ".info", icon,
                                  check_existing=False)
                self.note("retargeted",
                          f"Devs/Monitors/{EMU68_BOARD}.info BOARDTYPE="
                          f"{EMU68_BOARD}")
        else:
            self.note("note", "no emulator monitor file was present and "
                              "Picasso96 was not chosen, so no "
                              f"Devs/Monitors/{EMU68_BOARD} was created; tick "
                              f"Picasso96, or install it on the Amiga")

    def summary(self) -> str:
        if not self.enabled:
            return "Compatibility fixes were switched off."
        if not self.fixes:
            return "No compatibility changes were needed."
        return (f"{len(self.fixes)} compatibility change"
                f"{'s' if len(self.fixes) != 1 else ''} applied.")
