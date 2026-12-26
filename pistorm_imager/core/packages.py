"""Optional software to add to a Workbench installed from floppy images.

A Workbench built from the original disks is exactly what shipped in 1994: no
archiver, no installer, and no idea what WHDLoad is. The pieces almost everyone
adds next are listed here.

Each package can arrive by either of two routes:

* **From a donor system you already have.** An emulator installation such as
  PiMiga carries most of them, and so does any Workbench you have already set
  up; point at its System drive and whatever is there becomes available. This
  is the only route for anything that is not freely distributable - IBrowse and
  MiamiDx among them - which is why they are offered but never downloaded.
* **From Aminet.** Freely distributable packages are fetched over the network
  and cached under ``~/.cache/pistorm-imager/packages``, so a second card costs
  no download at all.

Not everything can be installed by copying files. VisualPrefs, MCP, NewIcons
and ToolsDaemon patch the ROM or the Workbench binaries and ship an Amiga
``Installer`` script to do it; there is no honest way to apply those from
Linux. Those packages are unpacked into a drawer on the card instead, ready to
be installed on the Amiga itself, and say so in their description.

Which packages make sense depends on the machine. An OCS A500 looking at its
own 15 kHz video wants FBlit and a tight palette; an AGA machine on the Pi's
HDMI wants Picasso96 and can afford Scalos. :func:`suggested` puts that
judgement in one place.
"""
from __future__ import annotations

import dataclasses
import enum
import json
import re
import shutil
import subprocess
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path

from . import ahi, amigainfo, netconf
from .compat import EMU68_BOARD
from .machines import Chipset, Cpu, Display, Machine, Pi
from .util import HUNK_HEADER, Progress, human_size

AMINET = "https://aminet.net/"

#  The emu68 driver stack: one archive carrying the Raspberry Pi's USB host
#  controller, its Ethernet port, NVMe storage and a TCP/IP stack. Written
#  once so that the packages taking files out of it cannot end up on four
#  different releases of it, each expecting a layout the others do not have.
DRIVER_STACK = ("https://github.com/rondoval/emu68-driver-stack/releases/"
                "download/v2.4.2/emu68-drivers-2.4.2.lha")
DRIVER_STACK_SOURCE = "https://github.com/rondoval/emu68-driver-stack/releases"
#  The same release, built against the unmerged JIT cache extensions that the
#  experimental Emu68 kernel carries. Its drivers do the cache housekeeping
#  around every transfer the cheap way, which only that kernel offers - and
#  their own installer refuses to run on a kernel without it, so this build is
#  taken only when that kernel is the one going onto the card.
DRIVER_STACK_RANGEOPS = ("https://github.com/rondoval/emu68-driver-stack/"
                         "releases/download/v2.4.2/"
                         "emu68-drivers-2.4.2-rangeops.lha")
#  Kernel flavour -> the build of the stack that belongs with it. The empty
#  key is an official Emu68, which is nearly every card.
DRIVER_STACK_BUILDS = {"": DRIVER_STACK, "rangeops": DRIVER_STACK_RANGEOPS}
USER_AGENT = "pistorm-imager"
#  Emu68's own tools, published as one zip. Several packages take different
#  parts of it, so the address is said once: two entries naming different
#  releases of the same file name would fight over the one cached copy.
EMU68_TOOLS = ("https://github.com/michalsc/Emu68-tools/releases/download/"
               "v1.1/Emu68-tools.zip")


class Category(enum.Enum):
    """How the packages are grouped when they are offered.

    In the order the Software Installation window shows them. Each is a card
    of its own there, so a group of one or two is a card that wastes its
    space and a group of thirty is one nobody reads to the end of.
    """

    GAMES = "Games"
    FILES = "Files and archives"
    NETWORK = "Internet"
    LOOK = "Workbench look"
    MEDIA = "Pictures, music and video"
    SPEED = "Speed and patches"
    EXTRAS = "Tools"
    #  Software that drives hardware on the Raspberry Pi itself rather than
    #  anything the Amiga shipped with.  It is a category of its own because
    #  what makes it suitable is a different question from the rest: not the
    #  chipset or the screen, but which Pi is on the board and which Emu68 is
    #  booting it.
    HARDWARE = "Emu68 and the Pi"
    #  Libraries and classes nobody chooses for their own sake. They are
    #  ticked when something that needs them is, and shown so a card says
    #  what it carries; turning one off takes what needs it off too.
    SYSTEM = "Libraries (ticked for you)"


#  Drawers an archive may carry that belong somewhere definite on the card.
#  A ``merge`` download is laid out like a Workbench disk, so its contents can
#  be placed without naming every file - which matters for an archive this
#  code cannot fetch and therefore cannot read the layout of in advance.
SYSTEM_DRAWERS = ("C", "L", "S", "Libs", "Devs", "Prefs", "Locale", "Rexxc",
                  "Classes", "Fonts", "Storage", "System", "Tools",
                  "Utilities", "Expansion")


#  The job of a TCP/IP stack: the bsdsocket.library every network program
#  opens.  Two packages do it and they cannot share a card: each installs its
#  own bsdsocket.library and its own copies of the network commands in C:.
ROLE_TCP_IP_STACK = "TCP/IP stack"
#  The job of the USB stack: the library and class drivers every USB device
#  goes through. Two of them cannot share one controller.
ROLE_USB_STACK = "USB stack"
#  The job of the PNG datatype: the class that answers for PNG files. Two
#  descriptors for one format are a coin toss at every file, so one is kept.
ROLE_PNG_DATATYPE = "PNG datatype"
#  Roles where only one package may be chosen at a time, as opposed to the
#  usual two that merely fight over the same part of the system.
EXCLUSIVE_ROLES = (ROLE_USB_STACK, ROLE_PNG_DATATYPE, ROLE_TCP_IP_STACK)
#  Neptune and Harald are published as one archive per processor. The same
#  archives are placed file by file, or staged whole for their own installers.
NEPTUNE_ARCHIVES = tuple(
    (cpu.value, "https://github.com/rondoval/neptune-usb-stack/releases/"
                f"download/v6.5/Neptune-6.5-{cpu.value[-3:]}.lha")
    for cpu in (Cpu.M68020, Cpu.M68040, Cpu.M68060))
HARALD_ARCHIVES = tuple(
    (cpu.value, "https://github.com/rondoval/harald/releases/download/v0.1/"
                f"Harald-0.1-{cpu.value[-3:]}-20261216.lha")
    for cpu in (Cpu.M68020, Cpu.M68040, Cpu.M68060))

#  The licence text of each library compiled into Amelinium, which the
#  archive keeps beside the program.
AMELINIUM_LICENCES = (
    "agl-LICENSE.txt", "brotli-LICENSE.txt", "dav1d-LICENSE.txt",
    "lhasa-LICENSE.txt", "libarchive-COPYING.txt", "libavc-LICENSE.txt",
    "libavif-LICENSE.txt", "libjxl-LICENSE.txt", "libjxl-PATENTS.txt",
    "libwebp-LICENSE.txt", "libwebp-PATENTS.txt", "mbedtls-LICENSE.txt",
    "videocodec-LICENSE.txt", "woff2-LICENSE.txt", "zlib-LICENSE.txt")

#  The commands of AmiNetXDuo's full stack for a 68020 or better that go in
#  C:. Left out: UpdateAmiNetXDuo, which fetches from the network, and the two
#  tools for its own Wi-Fi driver and WirelessManager.
AMINETXDUO_COMMANDS = (
    "AddNetInterface", "AddNetRoute", "CheckNetConfig", "CheckNetDevice",
    "ConfigureNetInterface", "CreateAmiNetXDuoStatusReport",
    "DeleteNetRoute", "GetNetStatus", "NetCapture", "NetDevStats", "NetEnv",
    "NetMeter", "NetPrefs", "NetSetup", "NetShutdown", "NetSwitch",
    "NetTrace", "Offline", "Online", "RemoveNetInterface", "ShowNetServices",
    "ShowNetStatus", "ShowTasks", "SyncReboot", "WatchTasks", "arp", "fetch",
    "host", "hostname", "httpd", "iperf", "nc", "netstat", "nslookup",
    "ping", "scp", "scp-runner", "sntp", "ssh", "telnet", "tftp",
    "traceroute", "whois")

#  The catalogue entry that provides Commodore's Installer.
INSTALLER_KEY = "installer"

#  Where a network interface's description goes - one file per device a
#  stack is to bring up.  A package that writes one is a network interface.
NET_INTERFACES = "Devs/NetInterfaces"

#  Where AmigaOS finds things for itself: through the assigns it makes as it
#  starts (C:, L:, S:, LIBS:, DEVS:, FONTS:, LOCALE:, ENVARC: under Prefs and
#  the Classes LIBS: is extended with) or because Workbench looks there by
#  position (WBStartup, Storage, System, Expansion).  A file a package puts in
#  one of these is installed into AmigaOS, so it stays on the drive the
#  machine boots from whichever drive keeps the program itself.
AMIGAOS_PLACES = frozenset({
    "c", "l", "s", "libs", "devs", "fonts", "locale", "prefs", "classes",
    "wbstartup", "storage", "system", "expansion", "rexxc"})


#  The drawers a Workbench installation has at the top of its drive besides
#  AmigaOS's own places: its tools, its utilities and the trashcan.  A
#  package's drawer inside one of these can go to another drive, but the
#  drawer itself never can - Workbench's own programs are in it, and moving
#  "SYS:Tools" took Commodities off the boot script's command path.
WORKBENCH_DRAWERS = AMIGAOS_PLACES | {"tools", "utilities", "trashcan"}


def in_amigaos(destination: str) -> bool:
    """Whether a destination on the drive is one of AmigaOS's own places."""
    top = destination.strip("/").partition("/")[0].lower()
    return not top or top in AMIGAOS_PLACES


def top_drawers(package: "Package") -> set[str]:
    """The top-level drawers a package names for its files, lower case."""
    download = package.download
    if download is None:
        return set()
    named = ([destination for _inside, destination in download.items]
             + [entry[1] for entry in download.pi_items]
             + [entry[1] for entry in download.with_items]
             + [download.stage]
             + [item.destination for item in download.write]
             + [item.destination for item in download.made]
             + [entry[1] for entry in download.rename]
             + [entry[1] for entry in download.retool]
             + [entry[1] for entry in download.tooltypes]
             + [icon.destination for icon in download.icons]
             + [entry[-1] for entry in download.cpu_items])
    return {name.strip("/").partition("/")[0].lower()
            for name in named if name.strip("/")}


def owns_drawer(key: str, top: str) -> bool:
    """Whether a top-level drawer is this package's alone, in the catalogue.

    AmiSSL is the only package that puts anything in AmiSSL, with the AmiSSL 6
    package added on top of it; Programs is shared by a dozen. A drawer only
    one package uses can go with it to another drive whole, and a path naming
    the drawer itself goes too. Packages joined by ``requires`` count as one
    user of the drawer, so AmiSSL 6 moves with AmiSSL 5.
    """
    if top.lower() in WORKBENCH_DRAWERS:
        return False
    users = {p.key for p in CATALOGUE if top.lower() in top_drawers(p)}
    if key not in users:
        return False
    linked = {key}
    grew = True
    while grew:
        grew = False
        for k in users - linked:
            package = CATALOGUE_BY_KEY[k]
            if linked & set(package.requires) \
                    or any(k in CATALOGUE_BY_KEY[m].requires for m in linked):
                linked.add(k)
                grew = True
    return users <= linked


@dataclasses.dataclass(frozen=True)
class Option:
    """One answer to a :class:`Choice`: the value stored and what it means."""

    value: str
    label: str
    help: str = ""


@dataclasses.dataclass(frozen=True)
class Choice:
    """A question a package asks the person building the card.

    What an answer changes is written on the files it affects, as a ``choice``
    rule naming this choice's key and the values it applies to, not here.
    """

    key: str
    label: str
    options: tuple[Option, ...]
    default: str
    help: str = ""

    @property
    def values(self) -> tuple[str, ...]:
        return tuple(option.value for option in self.options)


def picks_for(package: "Package",
              given: dict[str, str] | None = None) -> dict[str, str]:
    """Every choice of ``package`` with its answer: ``given``, else the default.

    An answer that is not one of the options is ignored; ``validate`` refuses
    it before a build gets here.
    """
    given = given or {}
    return {choice.key: given[choice.key] if given.get(choice.key)
            in choice.values else choice.default
            for choice in package.choices}


def rule_holds(rule: tuple[str, ...], picks: dict[str, str] | None) -> bool:
    """Whether a ``choice`` rule - the choice's key, then the values it applies
    to - holds for ``picks``. An empty rule always holds. Without answers, as
    for a caller that knows of no choices, only an empty rule holds."""
    if not rule:
        return True
    key, *values = rule
    return (picks or {}).get(key) in values


@dataclasses.dataclass(frozen=True)
class Icon:
    """An icon from the archive placed under another name with tool types set.

    The same as a ``Download.tooltypes`` entry, and limited to the answers of
    a package's choice by ``choice``.
    """

    inside: str
    destination: str
    name: str
    tooltypes: tuple[str, ...]
    choice: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Written:
    """A file this tool writes itself, rather than taking from an archive.

    ``unless`` names a combination of packages that makes the file wrong to
    write.  Two network interface files are right on a stack that brings up
    every interface it is given and wrong on one that carries a single
    interface: there the stack picks one of them and skips the other without
    saying so, and which one it picked is decided by the order of the drawer.

    ``only_with`` names packages that must all be chosen for the file to be
    written: the same description in another stack's own format is written
    beside the first, each wanted by the stack it is for.

    ``not_with`` names packages that each make the file wrong to write: a
    file that names its driver by a bare name is found by one stack and not
    by another, which needs the full path.

    ``choice`` limits the file to some answers of the package's choice: the
    choice's key, then the values it is written for.
    """

    name: str
    destination: str
    text: str
    unless: tuple[str, ...] = ()
    only_with: tuple[str, ...] = ()
    not_with: tuple[str, ...] = ()
    #  A setting that has to be non-empty for the file to be written: a file
    #  that only carries what the person entered has nothing to say until
    #  they enter something.
    when: str = ""
    #  Said in the log when the file is left out, because a file that is
    #  silently not written is the thing this project keeps finding.
    because: str = ""
    choice: tuple[str, ...] = ()

    def wanted(self, chosen: Iterable[str],
               picks: dict[str, str] | None = None) -> bool:
        if not rule_holds(self.choice, picks):
            return False
        installed = set(chosen)
        if not all(key in installed for key in self.only_with):
            return False
        if any(key in installed for key in self.not_with):
            return False
        if not self.unless:
            return True
        return not all(key in installed for key in self.unless)


@dataclasses.dataclass(frozen=True)
class Made:
    """A file this tool makes from one in the archive, for this card.

    A settings file whose contents the archive decides: AHI's has to name an
    audio mode, and which IDs exist is said by the driver's own modes file.
    """

    inside: str
    name: str
    destination: str
    #  Given the file in the archive and everything chosen for the card -
    #  and, where ``with_settings`` is set, the placeholder values too.
    make: Callable[..., bytes]
    with_settings: bool = False


@dataclasses.dataclass(frozen=True)
class ScummGame:
    """How ScummVM's launcher lists a game: the section its Add Game writes.

    Without one the game is on the card and ScummVM does not know it, so the
    launcher opens empty until somebody points Add Game at each drawer.
    """

    engine: str
    game: str
    description: str
    language: str = "en"
    platform: str = "pc"


@dataclasses.dataclass(frozen=True)
class Download:
    """A freely distributable archive, from Aminet or a named source.

    ``items`` maps paths inside the unpacked archive to destinations on the
    card. When it is empty the whole archive is unpacked into ``stage``
    instead, because the package installs itself with its own script.
    """

    path: str
    items: tuple[tuple[str, str], ...] = ()
    stage: str = ""
    #  Lay the archive out over the card by drawer name rather than by a list
    #  of files: everything in its C, Libs, Devs and S goes to the card's.
    merge: bool = False
    #  Where a person can fetch the archive by hand.  Some publishers put
    #  their downloads behind a page that will not serve them to anything but
    #  a browser, and then the cached copy is the only route.
    source: str = ""
    #  True when there is no URL that can be fetched without a browser. The
    #  build then uses a copy the user has put in the cache, and says where
    #  to get one when there is none, rather than downloading a login page
    #  and caching it as though it were the archive.
    manual: bool = False
    #  Paths inside the archive that must not be placed, because they are
    #  meant to be merged into a file the card already has rather than to
    #  replace it.
    skip: tuple[str, ...] = ()
    #  Files this tool writes itself.  An archive that ships templates for
    #  other people's hardware still needs one for the machine being built.
    write: tuple[Written, ...] = ()
    made: tuple[Made, ...] = ()
    #  The download is one file rather than an archive, and is placed as it
    #  is: ``items`` names it by its file name.
    plain: bool = False
    #  (path inside the archive, destination, name on the card). For an
    #  archive that ships one binary per processor: the card wants the one
    #  its machine has, under the name the icon launches.
    rename: tuple[tuple[str, str, str], ...] = ()
    #  (icon inside the archive, destination, name on the card, DefaultTool).
    #  A project icon runs its DefaultTool on the file beside it, which is
    #  how a script becomes something that can be double clicked. Borrowing
    #  an icon the archive already has and retargeting it beats inventing
    #  one: a hand-built DiskObject with no image draws as nothing at all.
    retool: tuple[tuple[str, str, str, str], ...] = ()
    #  (icon inside the archive, destination, name on the card, tool types to
    #  set, each written "KEY=value"). An icon can carry settings the program
    #  reads, and which of them is right is decided by the machine being built
    #  rather than by the archive.
    #
    #  Picasso96 is the case: it finds its graphics board through the BOARDTYPE
    #  tool type of its monitor icon and then opens LIBS:Picasso96/<that>.card.
    #  The archive ships that icon with no tool types at all - because its own
    #  installer asks which board you have and writes one - so an untouched copy
    #  left Picasso96 with no idea which card to load. It guesses, by scanning
    #  for an autoconfig board, and Emu68's VideoCore is not one: it is found
    #  through the Pi's device tree. So the guess failed and the boot said
    #  "Could not create graphics board context for 'Picasso96'".
    tooltypes: tuple[tuple[str, str, str, tuple[str, ...]], ...] = ()
    #  Icons placed like ``tooltypes``, each limited to some answers of the
    #  package's choice.
    icons: tuple[Icon, ...] = ()
    #  Publishers who build one archive per processor rather than one archive
    #  holding several binaries, as ``(a machines.Cpu value, the path)``.  The
    #  ``rename`` field above covers the other shape - one archive, a binary
    #  per CPU inside it - and this covers this one.
    #
    #  Recorded even where only one entry can ever be chosen.  Everything that
    #  can reach these archives runs on Emu68, which is a 68040-class core, so
    #  the 68040 build is the answer every time today; writing that one URL in
    #  and calling it the package would lose the actual rule, which is that
    #  the processor decides.
    per_cpu: tuple[tuple[str, str], ...] = ()
    #  The third shape: one archive with a drawer per processor, holding
    #  files of the same names. ``(a machines.Cpu value, path inside the
    #  archive, destination)``; the entries for the machine's processor join
    #  ``items``, or the first processor's where it is not listed. AmiSSL
    #  ships its libraries for the 68020 to 68040 and for the 68060 this way,
    #  and its installer asks which to copy.
    cpu_items: tuple[tuple[str, str, str], ...] = ()
    #  ``rename`` entries for the machine's processor, as ``(a machines.Cpu
    #  value, path inside the archive, destination, name on the card)``: the
    #  icon of a per-processor drawer that is placed under another name.
    cpu_rename: tuple[tuple[str, str, str, str], ...] = ()
    #  A publisher that keeps only its newest few builds under one release:
    #  ``path`` is then that release's GitHub API address and this is a
    #  regular expression for the file wanted from it. The newest file that
    #  matches is fetched. A fixed address into such a release is gone within
    #  weeks - YAM's nightly release keeps three builds per platform - and a
    #  card would quietly be built without the program.
    asset: str = ""
    #  Files inside the archive that are themselves the archive ``items``
    #  names, joined in this order. id Software's shareware episodes are DOS
    #  self-extractors inside a zip - DOOM's split over two floppies' worth
    #  of parts - and the data a card needs is inside those.
    inner: tuple[str, ...] = ()
    #  ``(path inside the archive, destination, Raspberry Pi models)``: files
    #  that belong only on a card for one of those Pis. A driver for the Pi's
    #  own wireless chip is no use, and no good to leave behind, on a Pi
    #  without it.
    pi_items: tuple[tuple[str, str, tuple[Pi, ...]], ...] = ()
    #  ``(path inside the archive, destination, package key)``: files placed
    #  only when that other package is on the card too, being inert without
    #  it - and a drawer of the same name would otherwise be made for nothing.
    with_items: tuple[tuple[str, str, str], ...] = ()

    @property
    def places_files(self) -> bool:
        """Whether this names what goes where, rather than being placed whole.

        Decided on everything that can name a file: deciding on ``items``
        alone once sent a package that only renamed or wrote its files to
        ``stage`` whole.
        """
        return bool(self.items or self.pi_items or self.with_items
                    or self.rename or self.write or self.retool
                    or self.tooltypes or self.icons or self.made)

    def for_kernel(self, flavour: str) -> "Download":
        """This download, built for the Emu68 kernel the card will run.

        Only the driver stack is published twice this way, and both builds
        have the same layout inside, so the address is all that changes.
        Anything else is returned untouched.
        """
        if not flavour or self.path not in DRIVER_STACK_BUILDS.values():
            return self
        wanted = DRIVER_STACK_BUILDS.get(flavour)
        if not wanted or wanted == self.path:
            return self
        return dataclasses.replace(self, path=wanted)

    def for_cpu(self, cpu: Cpu | None) -> "Download":
        """This download with ``path`` set to the build for ``cpu``.

        Falls back to the first entry, which is the oldest processor the
        publisher builds for and therefore the one that runs anywhere.
        """
        wanted = cpu.value if cpu is not None else ""
        if self.cpu_items:
            listed = {value for value, _i, _d in self.cpu_items}
            pick = wanted if wanted in listed else self.cpu_items[0][0]
            chosen = tuple((inside, destination)
                           for value, inside, destination in self.cpu_items
                           if value == pick)
            named = tuple((inside, destination, name)
                          for value, inside, destination, name
                          in self.cpu_rename if value == pick)
            return dataclasses.replace(self, items=self.items + chosen,
                                       rename=self.rename + named,
                                       cpu_items=(),
                                       cpu_rename=()).for_cpu(cpu)
        if not self.per_cpu:
            return self
        for value, path in self.per_cpu:
            if value == wanted:
                return dataclasses.replace(self, path=path)
        return dataclasses.replace(self, path=self.per_cpu[0][1])

    @property
    def url(self) -> str:
        if self.path.startswith(("http://", "https://")):
            return self.path
        return AMINET + self.path

    @property
    def where(self) -> str:
        """Where the archive is published, for saying so in the log."""
        if self.manual or self.source:
            return self.source or "its publisher"
        return "Aminet" if not self.path.startswith("http") else self.path
    @property
    def filename(self) -> str:
        return self.path.rsplit("/", 1)[-1]


def os_release(text: str) -> tuple[int, ...] | None:
    """An AmigaOS release as numbers to compare: "3.1.4" is (3, 1, 4).

    None when nothing was said - a drive brought from elsewhere, whose
    release is not known here - so no advice is given against it rather
    than advice made up.
    """
    try:
        found = tuple(int(part) for part in text.strip().split(".") if part)
    except ValueError:
        return None
    return found or None


#  MUI 5 for AmigaOS 3, as its developers publish it.
MUI5 = ("https://github.com/amiga-mui/muidev/releases/download/"
        "MUI-5.0-20210831/MUI-5.0-20210831-os3.lha")


@dataclasses.dataclass(frozen=True)
class OsAdvice:
    """Why a package is a poor choice on some releases of AmigaOS.

    Advice, never a refusal: the user is told why and may install it anyway.

    ``on`` names releases as "3.2" - which covers 3.2.1 to 3.2.3 - because
    the numbers are not in the order the releases came out: 3.5 and 3.9
    are years older than 3.2, so "3.5 and later" is not a range of numbers.
    ``below`` is for software that needs a newer AmigaOS than some, where
    the number is the requirement: everything older than it. ``source`` is
    where the reason was read, so it can be checked again.
    """

    why: str
    on: tuple[str, ...] = ()
    below: str = ""
    source: str = ""
    #  The release carries this itself, so anything needing it is satisfied
    #  by the release: it is not dragged onto the card as a requirement, and
    #  leaving it off takes nothing with it. Picasso96 needs a V43
    #  picture.datatype, and 3.2 has a newer one of its own.
    provided: bool = False

    def applies(self, release: tuple[int, ...] | None) -> bool:
        if release is None:
            return False
        lowest = os_release(self.below)
        if lowest is not None and release < lowest:
            return True
        return any(release[:2] == os_release(named)[:2] for named in self.on)


@dataclasses.dataclass(frozen=True)
class Clash:
    """Another package this one interacts badly with, and why.

    Declared on either side and read both ways: ticking either of the two
    with the other already chosen says so. ``source`` is where the reason
    was read, so it can be checked again.
    """

    other: str
    why: str
    source: str = ""
    #  The two cannot be on one card at all, rather than being advised
    #  against: the build refuses the pair.
    refused: bool = False


@dataclasses.dataclass(frozen=True)
class Package:
    key: str
    label: str
    description: str
    category: Category = Category.SYSTEM
    #  Where it comes from. Every package has one: software used to be able to
    #  come out of a donor system instead, which meant a card was built from
    #  whatever some other installation happened to hold.
    download: Download | None = None
    #  Recommended: ticked wherever it suits the machine and the screen.  This
    #  is the *only* statement of what a sensible card carries.  There used to
    #  be a second one - a hand-written list of keys inside ``suggested()`` -
    #  and the two disagreed about nine packages, so the tick boxes and the
    #  "suggest a set" button recommended different cards.
    default: bool = False
    #  Only worth having where the Pi's HDMI is driving an RTG screen.
    rtg_only: bool = False
    #  Not optional wherever it does suit the setup: without it the thing the
    #  user asked for does not work at all. An RTG display with no Picasso96
    #  has no RTG screen modes, so the HDMI output shows nothing.
    essential: bool = False
    #  Chipsets this makes sense on; empty means any.
    chipsets: tuple[Chipset, ...] = ()
    #  Waive the chipset restriction when there is an RTG screen: some of this
    #  is really about how much display there is, not which chips draw it.
    or_rtg: bool = False
    #  Only worth having where the Amiga's own video is actually being watched.
    native_only: bool = False
    #  Lines to add to S:User-Startup.  Copying a file into LIBS: is often not
    #  enough: Workbench 3.1 keeps using the icon.library in ROM unless
    #  something soft-kicks the one on disk over it, and a patch like FBlit
    #  does nothing until it is run.
    startup: tuple[str, ...] = ()
    #  Data files a startup line has to name, which only the archive can
    #  decide: ``(placeholder, destination drawer, how many)``.  The line
    #  carries ``{placeholder}`` and the build replaces it with the files the
    #  package actually put in that drawer, in name order, as ``SYS:`` paths.
    #
    #  Birdie is the case this exists for and it is worth writing down, because
    #  the failure was silent and looked like the software working.  Birdie
    #  takes the window-border patterns to use on its command line, and it was
    #  started with none: run with an empty PATTERNS list it opens a window
    #  titled "About Birdie 2000" instead - so every boot ended with an about
    #  box on the desktop and no patterns anywhere.  The names cannot be
    #  written into the catalogue, because the archive decides what patterns it
    #  ships, so they are read back off what was installed.
    #
    #  A line whose placeholder cannot be filled is dropped rather than written
    #  bare: an unfilled line is the very thing that opened the about box.
    startup_files: tuple[str, str, int] = ()
    #  Other packages this one cannot run without.  iGame, AmFTP, NetSurf and
    #  WookieChat are all MUI applications: copied on their own they land on
    #  the card, appear on Workbench and then do nothing at all when clicked,
    #  because muimaster.library is not there.  A dependency is pulled in
    #  whether or not the user thought to tick it.
    requires: tuple[str, ...] = ()
    #  Jobs this needs done by any package that does them, where it does not
    #  matter which: a network client needs a TCP/IP stack, not one stack in
    #  particular. Met by a chosen package of that ``role``; where there is
    #  none, the role's recommended package is brought in.
    requires_role: tuple[str, ...] = ()
    #  Packages that must come before this one when both are chosen: their
    #  startup lines are written first and their installers run first. Unlike
    #  ``requires`` it brings nothing in.
    after: tuple[str, ...] = ()
    #  How the archive is laid on the card when the package's own installer
    #  is to do the work - on the first boot, or by hand - instead of this
    #  tool copying the files and writing the startup lines itself.
    staged: Download | None = None
    note: str = ""
    #  Its archive is staged in Storage/Install but holds no Installer icon
    #  for the first-boot runner to start, so whoever wants it runs it.
    run_by_hand: bool = False
    #  What job this does, where two packages doing it are alternatives
    #  rather than companions. Ticking one while the other is on is worth a
    #  question - it is rarely what anybody means, and the two patch the same
    #  part of the system. Left empty for the great majority, which coexist
    #  perfectly well: three module players on one card is a preference, not
    #  a conflict.
    role: str = ""
    #  True when nobody would choose this for its own sake - it is here to
    #  satisfy something else. Such a package goes away with the last thing
    #  that needed it; one that is useful on its own stays, because turning
    #  off a browser should not take MUI away from everything else.
    support_only: bool = False
    #  A library that cannot wait for S:User-Startup.  It has to be soft-kicked
    #  from S:Startup-Sequence before IPrefs opens the ROM's copy, and a drive
    #  that brings its own boot script has nowhere to put that line - so the
    #  package is left out rather than installed where something opens it at
    #  the wrong moment.  Naming the library here keeps the rule with the
    #  package it belongs to instead of in a table in the builder.
    boot_library: str = ""
    #  Runs at the very top of S:Startup-Sequence, putting the newer copies
    #  of ROM modules the drive holds - in the drawers named for the machine
    #  - in place of the ROM's, and restarting once so they take over.
    loads_modules: bool = False
    #  A module this asks LoadModule to make reset-resident by name, as a
    #  path on the card, in the one command at the very top of
    #  S:Startup-Sequence that every such package shares.
    boot_module: str = ""
    #  Writes to the boot partition from the Amiga, which Emu68 mounts
    #  read-only unless the command line says unit0=rw.
    writes_boot: bool = False
    #  For a card in the PCMCIA slot of an A600 or A1200, and nothing at all
    #  on a machine without one.
    needs_pcmcia: bool = False
    #  Installed once for every drive this build fills with content, so a card
    #  with a Games drive and a Demos drive arrives with a launcher for each.
    per_content_drive: bool = False
    #  The preferences file inside such a launcher that names the drawers it
    #  scans, one ``Volume:drawer`` per line.  The name and the format belong
    #  to the launcher, so they are declared with it.
    content_list: str = ""
    #  When the list is split into named sections, the name of the one the
    #  drawers go in; it is written first, as ``[name]``, with a blank line
    #  after.  Empty for a list that is one drawer per line and nothing else.
    content_section: str = ""
    #  Words in a filled drive's name or folder that mean this package is
    #  about what is on it.  Nothing names a drive here: the words are what to
    #  look for in whatever drives the user set up.
    content_words: tuple[str, ...] = ()
    #  Warn when a drive matching ``content_words`` is being filled and this is
    #  not installed - the content then has nothing able to launch it.
    needed_for_content: bool = False
    #  Warn when this is installed and no drive matches ``content_words`` - it
    #  will open on an empty list.
    wants_content: bool = False
    #  Paths that prove this software is already on a drive being imported.
    #  Used to describe what an image brings, so the description follows the
    #  catalogue rather than a second list that has to be kept level with it.
    evidence: tuple[str, ...] = ()
    #  Raspberry Pi models this can work on; empty means any, which is every
    #  package that talks to the Amiga rather than to the Pi.  A package that
    #  names them is refused outright where the Pi is not one of them, and
    #  refused as well where nobody has said which Pi it is: an unanswered
    #  question is not permission.
    pi_models: tuple[Pi, ...] = ()
    #  The oldest Emu68 this works with, as (major, minor).  Unlike the Pi,
    #  this is a soft gate - a card can be built from a local zip or a folder
    #  that carries no version for anything to read - so an unknown version is
    #  allowed through and reported rather than refused.
    min_emu68: tuple[int, ...] = ()
    #  ``(config.txt key, smallest value)``: settings the card's config.txt
    #  must hold at least this for the package to work, raised when it is
    #  lower or absent and left alone when it is higher.  Only whole numbers
    #  are compared.
    config_minimums: tuple[tuple[str, int], ...] = ()
    #  The processor this needs.  Everything that can reach the packages which
    #  set it runs on Emu68, so it cannot refuse a real configuration today;
    #  it is here because it is the actual requirement, and the day a profile
    #  appears that does not satisfy it the rule is already written down.
    needs_cpu: Cpu | None = None
    #  A drawer this package wants the user's own Kickstart ROMs in, under the
    #  names it looks them up by. Commodore's ROMs cannot be downloaded, so
    #  they come from the folder the card's own Kickstart was chosen from,
    #  matched by checksum - WHDLoad refuses any image but the exact one.
    kickstart_drawer: str = ""
    #  The drawer a games menu is written into, from the games on the drives
    #  the card is filled with - for a launcher that shows a menu tree rather
    #  than scanning drawers itself.
    content_menu: str = ""
    #  Pictures, text or other material that is not needed to run the
    #  software and is offered rather than assumed, described for the
    #  question that offers it. Empty for a package that has none.
    media: str = ""
    #  Questions the package asks of whoever builds the card, each answer
    #  changing which files the package writes. The files carry the rule.
    choices: tuple[Choice, ...] = ()
    #  A game for ScummVM, registered in its scummvm.ini when both are on
    #  the card. Its path is where the package puts it.
    scummvm: ScummGame | None = None
    #  Releases of AmigaOS this is a poor choice on, and why: one that
    #  breaks there, or that the release already carries newer.
    os_advice: tuple[OsAdvice, ...] = ()
    #  Other packages this one interacts badly with, and why.
    clashes: tuple[Clash, ...] = ()
    #  Works only under Emu68 on a PiStorm: it drives the Raspberry Pi, or
    #  Emu68 itself. A package naming a Pi or an Emu68 version is that
    #  already; this is for the ones that name neither - the Pi's WiFi,
    #  the Pi's clock, Emu68's own tools.
    emu68_only: bool = False
    #  Drives the Pi's WiFi, and so reads the network entered on the Emu68
    #  step; without one, that network is on the card and nothing uses it.
    drives_wifi: bool = False
    #  Puts the RTG driver, Emu68's VideoCore.card, on the card itself, so the
    #  copy that otherwise follows the Emu68 release is not written over it.
    supplies_rtg_card: bool = False

    def suits(self, chipset: Chipset, display: Display, *,
              pi: Pi | None = None, cpu: Cpu | None = None,
              emu68_tag: str | None = None,
              machine: Machine | None = None,
              emu68: bool | None = None) -> bool:
        """Whether this package is worth having on the card being built.

        The three keyword arguments describe the Raspberry Pi side of the
        setup and default to "nobody said".  That default refuses anything
        naming ``pi_models`` on purpose: a caller that has not been told which
        Pi is on the board cannot honestly offer software that only works on
        some of them.
        """
        from . import emu68 as emu68_module                   # noqa: PLC0415
        #  ``emu68`` says whether the card runs under Emu68 - a PiStorm - and
        #  None is "nobody said", which refuses nothing: an A600 with a 68020
        #  card has no Pi to drive and no Emu68 to talk to.
        if emu68 is False and self.needs_emu68:
            return False
        if self.needs_pcmcia and machine is not None \
                and not machine.pcmcia_slot:
            return False
        if self.rtg_only and not display.uses_rtg:
            return False
        if self.native_only and not display.uses_native:
            return False
        if self.chipsets and chipset not in self.chipsets:
            if not (self.or_rtg and display.uses_rtg):
                return False
        if self.pi_models and pi not in self.pi_models:
            return False
        if self.needs_cpu is not None and cpu is not None \
                and not cpu.at_least(self.needs_cpu):
            return False
        if self.min_emu68 and not emu68_module.at_least(emu68_tag or "",
                                                        self.min_emu68):
            return False
        #  Nor anything that cannot have what it needs. A freeware adventure
        #  needs ScummVM, which needs an RTG screen; offered on a native one
        #  it could be ticked, and dragged ScummVM onto the card with it.
        return self.unsuited_need(chipset, display, pi=pi, cpu=cpu,
                                  emu68_tag=emu68_tag, machine=machine,
                                  emu68=emu68) is None

    @property
    def needs_emu68(self) -> bool:
        """Whether this only works on a PiStorm, under Emu68."""
        return self.emu68_only or bool(self.pi_models) or bool(self.min_emu68)

    def why_unsuited(self, chipset: Chipset, display: Display, *,
                     pi: Pi | None = None, cpu: Cpu | None = None,
                     emu68_tag: str | None = None,
                     machine: Machine | None = None,
                     emu68: bool | None = None) -> str:
        """Why this does not suit the card, in words; "" when it does."""
        from . import emu68 as emu68_module                   # noqa: PLC0415
        hardware = {"pi": pi, "cpu": cpu, "emu68_tag": emu68_tag,
                    "machine": machine, "emu68": emu68}
        if self.suits(chipset, display, **hardware):
            return ""
        if emu68 is False and self.needs_emu68:
            return ("It only works on a PiStorm, under Emu68, and this "
                    "machine has none.")
        if self.rtg_only and not display.uses_rtg:
            return "It is only useful with an RTG display."
        if self.native_only and not display.uses_native:
            return "It is only useful on the Amiga's own screen."
        #  Before the chipset: the Pi and the Emu68 build are chosen here,
        #  and the Amiga is what it is.
        if self.pi_models and pi not in self.pi_models:
            wanted = " or ".join(model.label for model in self.pi_models)
            return (f"It needs {wanted} on the board, and this card is being "
                    f"built for {pi.label if pi else 'another Pi'}.")
        if self.min_emu68 and not emu68_module.at_least(emu68_tag or "",
                                                        self.min_emu68):
            version = ".".join(str(part) for part in self.min_emu68)
            return (f"It needs Emu68 {version} or newer; choose one on the "
                    f"Emu68 step.")
        if self.needs_pcmcia and machine is not None \
                and not machine.pcmcia_slot:
            return (f"It is for the PCMCIA slot of an A600 or A1200, and the "
                    f"{machine.label} has none.")
        if self.needs_cpu is not None and cpu is not None \
                and not cpu.at_least(self.needs_cpu):
            return (f"It needs a {self.needs_cpu.label} or better, and this "
                    f"machine has a {cpu.label}.")
        need = self.unsuited_need(chipset, display, **hardware)
        if need is not None:
            return (f"It needs {need.label}, which does not suit this card: "
                    + (need.why_unsuited(chipset, display, **hardware)
                       or "it is not offered here."))
        return "It does not suit this chipset."

    def provided_by(self, release: tuple[int, ...] | None) -> bool:
        """Whether this release of AmigaOS carries this package's job itself."""
        return any(advice.provided and advice.applies(release)
                   for advice in self.os_advice)

    def os_reasons(self, release: tuple[int, ...] | None) -> list[str]:
        """Why this is a poor choice on this release of AmigaOS, if it is.

        Its own reasons, and those of what it brings with it: YAM on 1.3
        brings MUI classes that need 3.0, and the question belongs on the
        tick that brings them, not only on them. What the release carries
        itself is not brought, so says nothing.
        """
        label = ".".join(str(part) for part in release or ())
        out = [f"On AmigaOS {label}: {advice.why}"
               for advice in self.os_advice if advice.applies(release)]
        for key in expand([self.key], release):
            need = CATALOGUE_BY_KEY.get(key)
            if need is None or key == self.key:
                continue
            out += [f"On AmigaOS {label}, through {need.label}, which it "
                    f"needs: {advice.why}"
                    for advice in need.os_advice if advice.applies(release)]
        return out

    def clash_reasons(self, chosen: Iterable[str]) -> list[str]:
        """Why this does not belong beside software already chosen."""
        out: list[str] = []
        for key in sorted(set(chosen) - {self.key}):
            other = CATALOGUE_BY_KEY.get(key)
            if other is None:
                continue
            #  Two that need each other are not a clash, whatever else is
            #  said: FText runs on FBlit.
            if key in expand([self.key]) or self.key in expand([key]):
                continue
            found = [c.why for c in self.clashes if c.other == key] \
                + [c.why for c in other.clashes if c.other == self.key]
            if not found and self.role and self.role == other.role:
                found = [f"Both do the same job ({self.role}), and two at "
                         f"once fight over it."]
            out += [f"With {other.label}: {why}" for why in found]
        return out

    def advice(self, chipset: Chipset, display: Display, *,
               release: tuple[int, ...] | None = None,
               chosen: Iterable[str] = (),
               **hardware) -> list[str]:
        """Everything to tell somebody before this goes on the card."""
        said = self.why_unsuited(chipset, display, **hardware)
        return (([said] if said else []) + self.os_reasons(release)
                + self.clash_reasons(chosen))

    def unsuited_need(self, chipset: Chipset, display: Display, *,
                      pi: Pi | None = None, cpu: Cpu | None = None,
                      emu68_tag: str | None = None,
                      machine: Machine | None = None,
                      emu68: bool | None = None) -> "Package | None":
        """The first package this one needs that does not suit, if any."""
        def fits(other: "Package") -> bool:
            return other.suits(chipset, display, pi=pi, cpu=cpu,
                               emu68_tag=emu68_tag, machine=machine,
                               emu68=emu68)

        for key in self.requires:
            other = CATALOGUE_BY_KEY.get(key)
            if other is not None and not fits(other):
                return other
        #  A job anything may do is available while one of them suits.
        for role in self.requires_role:
            members = [p for p in CATALOGUE if p.role == role]
            if members and not any(fits(p) for p in members):
                return members[0]
        return None

    def archive(self, cpu: Cpu | None = None,
                kernel: str = "") -> "Download | None":
        """The download for this processor and this Emu68 kernel."""
        if self.download is None:
            return None
        return self.download.for_cpu(cpu).for_kernel(kernel)


STAGING = "Storage/Install"          # where self-installing packages land
AMISSL = "AmiSSL"                    # AmiSSL's own drawer on the system drive
AGS2 = "Programs/AGS2"               # the game selector and its menu

#  A ``{name}`` in a startup line, to be filled in before it is written.
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

#  Placeholders the *hardware* fills rather than the archive.  A startup line
#  can only be written once these are known, and they are known nowhere near
#  the catalogue - so they are named here and supplied by whoever builds the
#  card.
#
#  ``usb_unit`` is the one that exists: which unit of the USB host controller
#  the stack is attached to, which is a fact about the socket the user chose
#  and not about anything in the archive.
USB_UNIT = "usb_unit"
#  The Exec device Emu68 drives the SD card through, which depends on the Pi:
#  a mountlist for a partition on the card has to name it.
SD_DEVICE = "sd_device"
#  The time zone as a POSIX rule - ``GMT0BST,M3.5.0/1,M10.5.0`` - which is
#  what the Amiga's TZ variable and AmiTimeKeeper's TZ setting both take.
#  ``tz_line`` is the same as a settings line, empty where none is known, so
#  a settings file that is right without one is still written.
TIME_ZONE = "tz"
TIME_ZONE_LINE = "tz_line"
#  Where the host keeps its own: a TZif file, whose version 2 and later end
#  with the rule on a line of its own.
LOCALTIME = Path("/etc/localtime")


def host_time_zone(localtime: Path = LOCALTIME) -> str:
    """This computer's time zone as a POSIX rule, or "" where it has none.

    The card is being made by somebody for an Amiga that is almost always
    in the same room, so the clock it keeps should be theirs - read off the
    host rather than asked for, or left to be found in a readme.
    """
    try:
        data = localtime.read_bytes()
    except OSError:
        return ""
    if data[:4] != b"TZif" or data[4:5] < b"2" or not data.endswith(b"\n"):
        return ""
    rule = data[data.rstrip(b"\n").rfind(b"\n") + 1:].strip()
    try:
        text = rule.decode("ascii")
    except UnicodeDecodeError:
        return ""
    return text if re.fullmatch(r"[A-Za-z<][-+A-Za-z0-9<>,./:]*", text) else ""


def hardware_settings(pi: Pi | None,
                      time_zone: str | None = None) -> dict[str, str]:
    """The placeholders the machine decides, for files a package writes.

    The SD device is absent for a Pi nobody has named, so a file that needs
    one is left out rather than written naming the wrong device. The time
    zone is the host's unless one is given.
    """
    from . import bootcfg                                   # noqa: PLC0415
    overlay = bootcfg.sd_overlay_for(pi.value) if pi is not None else ""
    out = {SD_DEVICE: f"brcm-{overlay}.device"} if overlay else {}
    zone = host_time_zone() if time_zone is None else time_zone
    if zone:
        out[TIME_ZONE] = zone
    out[TIME_ZONE_LINE] = f"TZ={zone}\n" if zone else ""
    #  The network is DHCP and nothing else until somebody sets it.
    out.update(netconf.settings())
    return out


MOUNT_ADF_SCRIPT = '.key NAME/F\n;\n; MountADF - choose a disk image and mount it as a floppy drive.\n;\n; Written by the PiStorm imager. Double click it and it asks for the file,\n; or pass one:  Execute SYS:Utilities/ADF_Device/MountADF <file>.adf\n; Either way it hands the job to the ADF Device\'s own Insert.script, which\n; asks which unit, mounts it if it is not mounted, and tells DOS the disk\n; has changed - after which AD0: is on Workbench like any other floppy.\n;\nIF "<NAME>" EQ ""\n  RequestFile >ENV:PiStormADF TITLE "Choose a disk image to mount" PATTERN "#?.adf" NOICONS\n  IF EXISTS ENV:PiStormADF\n    IF NOT "$PiStormADF" EQ ""\n      Execute SYS:Utilities/ADF_Device/Insert.script $PiStormADF\n    ENDIF\n    Delete >NIL: ENV:PiStormADF\n  ENDIF\nELSE\n  Execute SYS:Utilities/ADF_Device/Insert.script <NAME>\nENDIF\n'

#  smb2fs ships no mountlist - its readme gives the lines to type - and only
#  the person with a share can name it, so the card gets this template to
#  fill in rather than a mount.
SMB_DOSDRIVER = (
    "/* SMB0 - a Windows, Mac or NAS shared folder, as an Amiga drive.\n"
    " *\n"
    " * Written by the PiStorm imager. Change the Startup line to your\n"
    " * server and share, then double click this file to mount it, or move\n"
    " * it and its icon to DEVS:DOSDrivers to have it mounted at every\n"
    " * boot. From a Shell: Mount SMB0: FROM SYS:Storage/DOSDrivers/SMB0\n"
    " * Unmount with: FbxDismount SMB0:\n"
    " *\n"
    " * smb://user:password@server/share   or   smb://server/share\n"
    " * NOPASSWORDREQ for a guest share; VOLUME=Name sets the name shown on\n"
    " * Workbench.\n"
    " */\n"
    "Handler   = L:smb2-handler\n"
    "StackSize = 65536\n"
    "Priority  = 5\n"
    "GlobVec   = -1\n"
    "Startup   = \"smb://server/share VOLUME=SMB\"\n")

#  A CD-ROM drive in the PCMCIA slot, as PcmciaCD's own CD0 mountlist has it
#  with the device and unit said outright - the archive's leaves them to its
#  icon's tool types.  PCD0, because AmigaOS 3.2 already has a CD0, for the
#  IDE port.
PCMCIA_CD_MOUNTLIST = (
    "/* PCD0: - a CD-ROM drive in the PCMCIA slot\n"
    " * Written by the PiStorm imager from PcmciaCD's own CD0. Double click\n"
    " * to mount it, or move it to DEVS:DOSDrivers to mount it at every boot.\n"
    " * Only unit 0 exists on the PCMCIA bus.\n"
    " */\n"
    "Device         = pcmciacd.device\n"
    "Unit           = 0\n"
    "FileSystem     = L:AmiCDFS\n"
    "Flags          = 0\n"
    "BlocksPerTrack = 32\n"
    "BlockSize      = 2048\n"
    "Reserved       = 0\n"
    "LowCyl         = 0\n"
    "HighCyl        = 11000\n"
    "Surfaces       = 1\n"
    "Buffers        = 64\n"
    "BufMemType     = 1\n"
    "Mask           = 0x7fffffff\n"
    "GlobVec        = -1\n"
    "Priority       = 10\n"
    "DosType        = 0x43444653\n"
    "StackSize      = 600\n"
    "Control        = \"LC BL=8 FB=32\"\n")

#  The WBStartup scripts Install-Zorro writes: Zorro as the desktop, Zorro as
#  a file manager window, and the meter.
ZORRO_START = (
    "; Starts Zorro with Workbench (written by Install-Zorro)\n"
    "Run >NIL: \"SYS:Utilities/Zorro\" DESKTOP\n"
    "; wait until it watches for AppIcons, before the other WBStartup "
    "programs\n"
    "SYS:Rexxc/WaitForPort ZORRO.DESKTOP\n")
ZORRO_WINDOW_START = (
    "; Starts Zorro with Workbench (written by Install-Zorro)\n"
    "Run >NIL: \"SYS:Utilities/Zorro\"\n")
ZORRO_METER_START = (
    "; Starts ZorroMeter with Workbench (written by Install-Zorro)\n"
    "Run >NIL: \"SYS:Utilities/ZorroMeter\"\n")

#  The SD card's FAT32 boot partition as an Amiga volume. Emu68's SD driver
#  hands AmigaOS the whole card as unit 0, and the imager puts the boot
#  partition in the first MBR slot, which is what FAT\1 selects.
BOOT_PARTITION_MOUNTLIST = (
    "/* EMU68: - the SD card's Emu68 boot partition (config.txt, the kernel)\n"
    " * Written by the PiStorm imager. Unit 0 is the whole card; FAT\\1 picks\n"
    " * the first partition in its MBR, which is the boot partition. Emu68\n"
    " * makes unit 0 read-only unless the card is set to let the Amiga\n"
    " * write to it.\n"
    " */\n"
    "FileSystem     = L:fat95\n"
    "Device         = {sd_device}\n"
    "Unit           = 0\n"
    "Flags          = 0\n"
    "Surfaces       = 1\n"
    "BlocksPerTrack = 1\n"
    "BlockSize      = 512\n"
    "LowCyl         = 0\n"
    "HighCyl        = 0\n"
    "Buffers        = 50\n"
    "BufMemType     = 1\n"
    "StackSize      = 4096\n"
    "Priority       = 5\n"
    "GlobVec        = -1\n"
    "DosType        = 0x46415401\n"
    "Activate       = 1\n"
)


#  Matthias Muench's Lumi picture datatypes: one Aminet archive each, all laid
#  out alike. The base class is the 68020 build and DataTypes-680x0 carry the
#  others, with the descriptor in Devs/DataTypes. Freeware, and the archives may
#  be redistributed unmodified. Each wants picture.datatype V43 and a 68020, and
#  none an FPU. ``(name, what it reads, version, note)``.
LUMI_FORMATS: tuple[tuple[str, str, str, str], ...] = (
    ("PNG", "PNG pictures, alpha channel included", "47.2",
     "It answers for PNG, as WarpPNG does, so the two are alternatives."),
    ("AVIF", "AVIF pictures, the AV1 still image format of the web", "47.1",
     "It needs picture.datatype 47.9 or newer for transparency."),
    ("WebP", "WebP pictures, lossy and lossless, with transparency", "47.2",
     ""),
    ("TIFF", "TIFF pictures", "47.1", ""),
    ("HEIC", "HEIC pictures, the HEVC still image format of recent cameras",
     "47.1", ""),
    ("SVG", "SVG vector pictures, drawn at the size asked for", "47.2",
     "LumiSVG-UTF8, its descriptor for UTF-8 names, is left out."),
    ("BMP", "BMP pictures", "47.2", ""),
    ("ICO", "Windows icon and cursor files", "47.1", ""),
    ("PCX", "PCX pictures", "47.2", ""),
    ("PSD", "Photoshop PSD pictures", "47.1", ""),
    ("TGA", "TGA pictures", "47.2", ""),
)


def _lumi(name: str, reads: str, version: str, note: str,
          requires: tuple[str, ...]) -> Package:
    """The catalogue entry for one Lumi picture datatype."""
    low = name.lower()
    drawer = f"Lumi{name}"
    return Package(
        f"lumi{low}", f"{name} pictures (Lumi{name} datatype)",
        f"{reads[0].upper()}{reads[1:]} through datatypes, so MultiView, "
        "Workbench backdrops and every program that loads pictures that way "
        "can open them.",
        category=Category.MEDIA,
        download=Download(
            f"util/dtype/{drawer}.lha",
            ((f"{drawer}/Devs/DataTypes/{drawer}", "Devs/DataTypes"),
             (f"{drawer}/Devs/DataTypes/{drawer}.info", "Devs/DataTypes")),
            cpu_items=tuple(
                (cpu.value,
                 f"{drawer}/Classes/DataTypes" + (
                     "" if cpu is Cpu.M68020 else f"-{cpu.value}")
                 + f"/lumi{low}.datatype", "Classes/DataTypes")
                for cpu in (Cpu.M68020, Cpu.M68030, Cpu.M68040,
                            Cpu.M68060))),
        requires=requires,
        needs_cpu=Cpu.M68020,
        note=f"{drawer} {version}, built for the card's processor. {note}".rstrip(),
        evidence=(f"Classes/DataTypes/lumi{low}.datatype",),
        role=ROLE_PNG_DATATYPE if name == "PNG" else "",
        os_advice=(
            OsAdvice(below='3.5',
                     why='It needs AmigaOS 3.5 or newer (picture.datatype '
                         'V43).',
                     source=f'https://aminet.net/util/dtype/{drawer}.readme'),
        ),
    )


CATALOGUE: list[Package] = [
    # ----------------------------------------------------------- system
    Package(
        "whdload", "WHDLoad",
        "Runs floppy games and demos from the hard drive. Almost every game "
        "collection is built around it.",
        category=Category.GAMES,
        #  MMULib and a newer SetPatch were once required here, on the
        #  reasoning that a 68040 needs modern CPU support. Tested, the
        #  opposite is true: either of them stops every WHDLoad game dead.
        #  Aminet's dev/misc/WHDLoad_usr.lha is a 2007 upload of 16.8 and has
        #  not moved since; the author's own site serves the current release.
        #  A card built from Aminet came out older than the ready-made
        #  distributions it was competing with.
        download=Download("https://whdload.de/whdload/WHDLoad_usr.lha",
                          (("WHDLoad/C/WHDLoad", "C"),
                           ("WHDLoad/C/WHDLoadCD32", "C"),
                           ("WHDLoad/C/Patcher", "C")),
                          source="whdload.de"),
        default=True,
        #  Nearly every slave asks WHDLoad for the Kickstart the game expects
        #  and will not start without it. Those are Commodore ROM images:
        #  nobody publishes them. The user's own are in the folder the card's
        #  Kickstart came from, so the ones WHDLoad can use are copied from
        #  there - with the relocation tables WHDLoad also insists on, which
        #  are published, beside them.
        kickstart_drawer="Devs/Kickstarts",
        requires=("whdload_kickstarts",),
        note="Games that need a Kickstart image find it in Devs/Kickstarts: "
             "every ROM WHDLoad has a relocation table for is copied there, "
             "under the name it looks for, from the folder chosen for "
             "WHDLoad's Kickstarts - or the card's Kickstart's own folder. "
             "A 1.3 ROM is the one most games want.",
        content_words=("game", "demo", "whdload"),
        needed_for_content=True,
        evidence=("C/WHDLoad",),
        clashes=(
            Clash('mcp',
                  why="WHDLoad's FAQ says MCP 1.30's ScreenManager makes WHDLoad's OpenScreenTags call crash, and to disable the ScreenManager in MCP.",
                  source='https://whdload.de/whdload/WHDLoad_usr.lha'),
            Clash('picasso96',
                  why="WHDLoad's bug list says that with Picasso96 the monitor driver's FakeNativeModes must be NO, or there are graphics errors and maybe crashes.",
                  source='https://whdload.de/whdload/WHDLoad_usr.lha'),
        ),
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://whdload.de/docs/en/need.html'),
        ),
    ),
    Package(
        "lha", "LhA",
        "The archiver Amiga software is distributed in. Without it very little "
        "downloaded from Aminet can be unpacked.",
        category=Category.FILES,
        #  Aminet ships LhA as a self-extracting Amiga program - which is
        #  what an archiver has to be, since you need one to unpack the
        #  other. The archive inside it is an ordinary LhA one, so it is
        #  taken out here and the right build installed, rather than leaving
        #  the card with no archiver until somebody runs the extractor.
        download=Download("util/arc/lha.run",
                          rename=(("lha_68040", "C", "LhA"),)),
        default=True,
        note="The 68040 build, which is what Emu68 provides.",
    ),
    Package(
        "installer", "Installer",
        "Commodore's installer, which most third-party install scripts expect "
        "to find and fail without.",
        category=Category.EXTRAS,
        download=Download("util/misc/Installer-43_3.lha",
                          (("Installer43_3/Installer", "C"),)),
        default=True,
        os_advice=(
            OsAdvice(on=('3.2', '3.5', '3.9'),
                     why='This AmigaOS ships a newer Installer, which this one (43.3) would replace with an older copy.',
                     source='https://www.codewiz.org/projects/amiga/V44_Changes/V44_Changes_guide/',
                     provided=True),
        ),
    ),
    Package(
        "newinstaller", "NewInstaller",
        "Makes the Commodore Installer's script windows look like something "
        "from this century, and can stand in for it entirely. Installer "
        "scripts that other software ships then run through this instead.",
        category=Category.EXTRAS,
        #  Its own Install script copies the program into C: and its
        #  libraries with copylib, which is what these lines do. The
        #  rest - its demos, its documentation, the tool that sets a theme -
        #  is staged, because choosing a theme is a decision and this cannot
        #  make it.
        #
        #  Library by library, not the drawer: the drawer also holds
        #  openurl.library 3.0, which the script copies only when asked to
        #  and only where there is none - and which loads L:OpenURL-Handler,
        #  a file the archive does not carry.  Copied anyway, every program
        #  that opens it stops on "openurl.library was unable to load
        #  L:OpenURL-Handler into memory. Please reinstall." - iGame among
        #  them, through its Urltext class.  NewInstaller itself never needs it.
        #
        #  reqtools.library, which it "strongly needs", comes from the ReqTools
        #  package rather than from this drawer: named here, NewInstaller's
        #  copy would outrank the one somebody ticked ReqTools for.
        download=Download(
            "util/wb/NewInstaller17.lha",
            (("NewInstaller1_7/NewInstaller", "C"),
             ("NewInstaller1_7/Libs/guigfx.library", "Libs"),
             ("NewInstaller1_7/Libs/render.library", "Libs"),
             ("NewInstaller1_7/Libs/identify.library", "Libs"),
             ("NewInstaller1_7/Catalogs", "Locale/Catalogs"),
             ("NewInstaller1_7/Defaults", STAGING + "/NewInstaller/Defaults"),
             ("NewInstaller1_7/Tools", STAGING + "/NewInstaller/Tools"),
             ("NewInstaller1_7/Docs", STAGING + "/NewInstaller/Docs"))),
        requires=("reqtools",),
        note="Installed as C:NewInstaller. To have it replace the Commodore "
             "Installer outright, run its own Install from Storage/Install "
             "on the Amiga - it asks questions this cannot answer for you.",
    ),
    Package(
        "kingcon", "KingCON",
        "A console handler with a command history, filename completion and "
        "an editable command line - what the Shell should always have been. "
        "The handler goes into L: and the mountfile into DEVS:DOSDrivers.",
        category=Category.EXTRAS,
        download=Download(
            "util/shell/KingCON_1.3.lha",
            (("KingCON1.3/Handler/KingCON-handler.020", "L"),
             ("KingCON1.3/Docs", STAGING + "/KingCON/Docs"),
             ("KingCON1.3/Installation", STAGING + "/KingCON"))),
        note="The 68020 build of the handler is installed. Its own "
             "Installation script, in Storage/Install, mounts it as the "
             "console and can make it the default - which changes how every "
             "Shell on the card behaves, so it is left for you to decide.",
        run_by_hand=True,
    ),
    Package(
        "blazewcp", "BlazeWCP",
        "A 32-bit chunky-to-planar patch for the OS chunky functions, which "
        "is what anything drawing a chunky picture on a planar screen goes "
        "through.",
        category=Category.SPEED,
        download=Download("util/boot/BlazeWCP178.lha",
                          (("BlazeWCP", "C"),
                           ("BlazeWCP.guide", STAGING + "/BlazeWCP"))),
        startup=("IF EXISTS C:BlazeWCP",
                 "   C:BlazeWCP >NIL:",
                 "EndIF"),
        note="Started from S:User-Startup. It patches the operating "
             "system's chunky drawing, so if anything draws oddly, take that "
             "line out and reboot.",
        clashes=(
            Clash('picasso96',
                  why='Its guide says it must start after SetPatch but before Picasso96, and that it is of little use with a graphics card.',
                  source='https://aminet.net/util/boot/BlazeWCP178.lha'),
        ),
    ),
    Package(
        "mmulib", "68k CPU libraries (MMULib)",
        "Modern replacements for the CPU support libraries. Workbench 3.1 "
        "ships 68040.library 37.30 from 1994; these are maintained, and a "
        "PiStorm is a 68040-class machine that depends on them.",
        category=Category.SPEED,
        #  Thomas Richter's MMULib, freely distributable from Aminet.
        #
        #  NOT on by default, and not to be taken lightly: with these
        #  installed, every WHDLoad game dies the moment it is launched -
        #  a yellow screen, which is a CPU exception with no operating
        #  system left to draw a Guru, then nothing.  Proven by building
        #  the same card with and without them and running the same game.
        download=Download("util/libs/MMULib.lha",
                          (("MMULib/Libs", "Libs"),)),
        note="Do not install this on a card for games: it stops every "
             "WHDLoad title from starting. Worth having on a machine used "
             "for applications, where the newer CPU support is the point.",
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/libs/MMULib.readme'),
        ),
        clashes=(
            Clash('whdload',
                  why='With MMULib installed every WHDLoad game stops at a '
                      'yellow screen, a CPU exception, the moment it is '
                      'launched on a PiStorm.',
                  refused=True),
        ),
    ),
    Package(
        "mui", "MUI",
        "Magic User Interface: the toolkit a great deal of Amiga software "
        "draws itself with. Nothing that needs it will start without it.",
        category=Category.SYSTEM,
        #  MUI is not a drawer of files that can be scattered into LIBS: - it
        #  expects to be found through a MUI: assign, with its own libraries
        #  and locale added to the system's.  This is how a real MUI install
        #  is arranged, and how the donor systems carry it.
        #  MUI 5 on a 68020 or better, from its publisher - the direct
        #  successor of 3.8, by permission of its author, and built for the
        #  68020 up, so a 68000 keeps 3.8. Both archives keep it in a MUI
        #  drawer. 3.8 is not enough for current software: iGame 2.6.1, which
        #  says it needs "MUI 3.8 or higher", stalled before opening its
        #  window on an AmigaOS 3.2 card with 3.8, and opened with 5.0 on the
        #  same card - proven in FS-UAE on a 68040, with 256 MB.
        download=Download(
            "util/libs/mui38usr.lha", (("MUI", "System/MUI"),),
            per_cpu=(
                (Cpu.M68000.value, "util/libs/mui38usr.lha"),
                *((cpu.value, MUI5) for cpu in (Cpu.M68020, Cpu.M68030,
                                                Cpu.M68040, Cpu.M68060)),
            )),
        #  MUI reads its configuration from ENV:MUI, which Workbench fills
        #  from ENVARC: at boot.  Without it every MUI application starts on
        #  built-in defaults and loses whatever the donor had set up.
        #  MUI's own key is picked up by the key rule in
        #  resolve_dependencies, which matches it to this drawer's name.
        startup=(
            "IF EXISTS SYS:System/MUI",
            "   Assign >NIL: MUI: SYS:System/MUI",
            "   IF EXISTS MUI:Libs",
            "      Assign >NIL: ADD LIBS: MUI:Libs",
            "   EndIF",
            "   IF EXISTS MUI:Locale",
            "      Assign >NIL: ADD LOCALE: MUI:Locale",
            "   EndIF",
            "EndIF",
        ),
    ),
    Package(
        "mcc_nlist", "MUI NList classes",
        "The list classes a great deal of MUI software is built on - iGame's "
        "games list among them. Not part of MUI itself.",
        category=Category.SYSTEM,
        download=Download(
            "dev/mui/MCC_NList-0.128.lha",
            (("MCC_NList/Libs/MUI/AmigaOS3", "System/MUI/Libs/mui"),)),
        requires=("mui",),
        support_only=True,
    ),
    Package(
        "mcc_texteditor", "MUI TextEditor class",
        "The editable text class MUI software uses for anything longer than "
        "a line. Not part of MUI itself.",
        category=Category.SYSTEM,
        download=Download(
            "dev/mui/MCC_TextEditor-15.56.lha",
            (("MCC_TextEditor/Libs/MUI/AmigaOS3", "System/MUI/Libs/mui"),)),
        requires=("mui",),
        support_only=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/dev/mui/MCC_TextEditor-15.56.readme'),
        ),
    ),
    Package(
        "mcc_urltext", "MUI UrlText class",
        "Draws a clickable web address inside a MUI window. iGame lists it "
        "as optional; without it the window still opens.",
        category=Category.SYSTEM,
        download=Download("dev/mui/MCC_Urltext.lha",
                          (("MCC_Urltext/MUI/Urltext.mcc",
                            "System/MUI/Libs/mui"),)),
        requires=("mui",),
        support_only=True,
    ),
    Package(
        "mcc_betterstring", "MUI BetterString class",
        "The text-entry field most MUI software uses in place of MUI's own. "
        "Not part of MUI itself.",
        category=Category.SYSTEM,
        download=Download(
            "dev/mui/MCC_BetterString-11.36.lha",
            (("MCC_BetterString/Libs/MUI/AmigaOS3", "System/MUI/Libs/mui"),)),
        requires=("mui",),
        support_only=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/dev/mui/MCC_BetterString-11.36.readme'),
        ),
    ),
    Package(
        "mcc_thebar", "MUI TheBar class",
        "The toolbar class behind the button rows in YAM and other MUI "
        "programs. Not part of MUI itself.",
        category=Category.SYSTEM,
        download=Download(
            "dev/mui/MCC_TheBar-26.22.lha",
            (("MCC_TheBar/Libs/MUI/AmigaOS3", "System/MUI/Libs/mui"),)),
        requires=("mui",),
        support_only=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/dev/mui/MCC_TheBar-26.22.readme'),
        ),
    ),
    Package(
        "codesets", "codesets.library",
        "Character set conversion, which mail, IRC and web software use to "
        "read text written on other computers.",
        category=Category.SYSTEM,
        download=Download(
            "util/libs/codesets-6.22.lha",
            (("Libs/AmigaOS3/codesets.library", "Libs"),
             #  The tables for the code pages it does not build in. Without
             #  them a message in one of these arrives as the wrong letters.
             ("Charsets", "Libs/Charsets"))),
        support_only=True,
        evidence=("Libs/codesets.library",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/libs/codesets-6.22.readme'),
        ),
    ),
    Package(
        "loadmodule", "LoadModule",
        "Puts a newer copy of a Kickstart module in place of the one in ROM "
        "and keeps it there across a reset. It is how an A600 or A1200 on an "
        "older Kickstart gets the IDE driver that reaches past 4 GB.",
        category=Category.SYSTEM,
        download=Download("util/boot/LoadModule.lha",
                          (("LoadModule/LoadModule", "C"),)),
        support_only=True,
        evidence=("C/LoadModule",),
        loads_modules=True,
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='AmigaOS 3.2 carries LoadModule on its Modules disk.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt',
                     provided=True),
        ),
    ),
    Package(
        "pistormboot", "PiStormBoot",
        "A setup menu for Emu68 that opens at boot while the right mouse "
        "button is held: JIT settings, the options of cmdline.txt and "
        "config.txt, and backup slots for both files.",
        category=Category.HARDWARE,
        #  Freeware that may be passed on only complete and unchanged, so the
        #  archive is fetched whole from Aminet; the module goes into DEVS:
        #  and the guide, readme and the backup slot files into the staging
        #  drawer. Not placed: IsResident, which the readme gives to a classic
        #  PiStorm in an A500 and which Emu68 does not use.
        download=Download(
            "util/boot/PiStormBoot.lha",
            (("PiStormBoot/PiStormBoot", "Devs"),
             ("PiStormBoot/PiStormBoot.guide", STAGING + "/PiStormBoot"),
             ("PiStormBoot/PiStormBoot.readme", STAGING + "/PiStormBoot"),
             ("PiStormBoot/SD-Card", STAGING + "/PiStormBoot/SD-Card"))),
        requires=("loadmodule",),
        boot_module="DEVS:PiStormBoot",
        writes_boot=True,
        note="Loaded by LoadModule from the first line of "
             "S:Startup-Sequence, in the same command as any other module. "
             "Hold the right mouse button at boot for the menu, or the left "
             "to skip it. The boot partition is made writable from the "
             "Amiga so it can save. It rewrites the card's config.txt and "
             "cmdline.txt, so an Update from the Imager replaces what was "
             "set in the menu, and a wrong clock or voltage can stop the Pi "
             "booting: keep copies of both files on another computer. The "
             "backup page needs the slot files in Storage/Install/"
             "PiStormBoot/SD-Card copied to the boot partition. Freeware: "
             "the archive is kept complete. Not loaded over the 3.2 disc "
             "install's ROM update, which crashed when more modules were "
             "loaded over it.",
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs Kickstart 3.0 or newer.',
                     source='https://aminet.net/util/boot/PiStormBoot.readme'),
        ),
    ),
    Package(
        "openurl", "OpenURL",
        "Lets a program open a web link in whichever browser you use - "
        "click an address in a mail or a chat and it appears in the browser.",
        category=Category.NETWORK,
        download=Download(
            "comm/www/OpenURL-7.18.lha",
            #  Exactly what its installer copies: the library, the command
            #  scripts call, and the preferences editor - which is how a
            #  browser in a drawer its defaults do not know is named. The
            #  7.x library starts its own handler process; the separate
            #  L:OpenURL-Handler that version 3.0 needed is gone, which is
            #  why NewInstaller's 3.0 copy is not used.
            (("Libs/AmigaOS3/openurl.library", "Libs"),
             ("C/AmigaOS3/OpenURL", "C"),
             ("Prefs/AmigaOS3/OpenURL", "Prefs"))),
        note="Its built-in list knows NetSurf, AWeb and IBrowse by name; "
             "while the browser is running a link goes straight to it. Set "
             "the browser's location in Prefs/OpenURL to have one started.",
        evidence=("Libs/openurl.library",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/comm/www/OpenURL-7.18.readme'),
        ),
    ),
    Package(
        "filesysbox", "filesysbox.library",
        "The file system layer several modern Amiga file systems are built "
        "on, the SMB client among them.",
        category=Category.SYSTEM,
        download=Download(
            "util/libs/filesysbox.m68k-amigaos.lha",
            (("C/FbxDismount", "C"),),
            #  One build per processor, as its own installer chooses; the
            #  020 build is the one for a 68040.
            rename=(("Libs/filesysbox.library.020", "Libs",
                     "filesysbox.library"),)),
        support_only=True,
        evidence=("Libs/filesysbox.library",),
    ),
    Package(
        "igame", "iGame",
        "A launcher that lists WHDLoad games with their screenshots.",
        category=Category.GAMES,
        #  Nothing from a donor. A donor's copy is whatever its author
        #  installed - PiMiga's is v2.1 from 2022 - and it arrives with that
        #  person's games list, their screenshots and their settings, all
        #  written against their machine. The release from Aminet is the whole
        #  package and starts empty, which is what a program that scans your
        #  own drives should do.
        download=Download(
            "util/misc/igame.lha",
            items=(("iGame-v3.0.0", "Programs/iGame"),),
            #  One binary per processor is shipped; Emu68 gives a PiStorm a
            #  68040, and the icon launches whatever is called "iGame".
            rename=(("iGame-v3.0.0/iGame.040", "Programs/iGame", "iGame"),),
            #  guigfx.library and render.library draw its screenshots, and
            #  on a PiStorm they stop iGame launching anything: it lists the
            #  games and does nothing when one is clicked.  iGame's own site
            #  names these two, and no_guigfx=1 with the libraries left off
            #  is the fix.  They are optional, so the card does without them.
            #
            #  This used to say the cause was the 153 floating point
            #  instructions in render.library meeting a 68040 with no FPU.
            #  That is wrong twice over: Emu68 provides an FPU unless the
            #  card is booted with "nofpu", which this tool never writes, and
            #  every one of those instructions is a 68040 on-chip operation -
            #  not one 68881 transcendental needing a trap the emulator might
            #  not service.  The fix stands on what was observed; the reason
            #  is unestablished.  See the README.
            write=(Written("igame.prefs", "Programs/iGame",
                         "default_collection=Default\n"
                         "no_guigfx=1\n"
                         "filter_use_enter=0\n"
                         "hide_side_panel=0\n"
                         "start_with_favorites=0\n"
                         "save_stats_on_exit=0\n"
                         "no_smart_spaces=0\n"
                         "titles_from_dirs=1\n"
                         "hide_screenshots=1\n"
                         "screenshot_width=320\n"
                         "screenshot_height=256\n"),)),
        #  Its window is built from MUI classes that MUI itself does not
        #  carry, so a card with no donor still has everything it opens.
        requires=("mui", "mcc_nlist", "mcc_texteditor", "mcc_urltext",
                  "wbrun"),
        default=True,
        per_content_drive=True,
        content_words=("game",),
        wants_content=True,
        content_list="collections.prefs",
        content_section="Default",
        os_advice=(
            OsAdvice(below='2.1',
                     why='It needs Kickstart 2.04 and Workbench 2.1 or newer.',
                     source='https://aminet.net/util/misc/igame.readme'),
        ),
    ),
    Package(
        "identify", "identify.library",
        "Lets tools name the hardware they are running on. A dependency of "
        "several of the others.",
        category=Category.SYSTEM,
        #  IdentifyUsr, not Identify. Aminet still carries the 1997 upload
        #  under the shorter name and it is version 8.2; the author's current
        #  release is 45.1, dated August 2025, and lives here. The archive
        #  ships a 68000 build beside it - identify.library_000 - which is not
        #  what a PiStorm is.
        download=Download("util/libs/IdentifyUsr.lha",
                          (("Identify/libs/identify.library", "Libs"),)),
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/libs/IdentifyUsr.readme'),
        ),
    ),
    Package(
        "copyicon", "CopyIcon",
        "Copies an icon's image onto another file, which is how a hand-made "
        "icon set gets applied.",
        category=Category.LOOK,
        download=Download("util/wb/CopyIcon44.lha",
                          (("CopyIcon44/CopyIcon", "C"),)),
        os_advice=(
            OsAdvice(below='3.2',
                     why='It needs the icon.library of AmigaOS 3.5 or newer (3.1.4 and 3.2 have one too).',
                     source='https://aminet.net/util/wb/CopyIcon44.readme'),
        ),
    ),
    Package(
        "mcp", "MCP",
        "Master Control Program: a large collection of system patches and "
        "commodities. Patches the system, so it installs itself on the Amiga.",
        category=Category.SPEED,
        download=Download("util/cdity/MCP130.lha", stage=STAGING + "/MCP"),
        note="Its Installer is staged in Storage/Install and run on the "
             "first boot, unless you chose otherwise.",
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='The AmigaOS 3.2 FAQ names MCP among the system hacks it warns may crash the machine.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
            OsAdvice(on=('3.9',),
                     why="Its diskfont.library patch breaks 3.9's font cache, and its Processor option stops RAD: from being reset-proof.",
                     source='https://discmaster.textfiles.com/file/2003/AACD%2021.iso/AACD/Magazine/OS3.9/FAQ/compatibility.html'),
        ),
        clashes=(
            Clash('magicmenu',
                  why='MCP\'s guide says its "Force NewLook-Menus" cannot be used with MagicMenu.',
                  source='https://aminet.net/util/cdity/MCP130.lha'),
        ),
    ),
    Package(
        "toolsdaemon", "ToolsDaemon",
        "Adds your own entries to the Workbench Tools menu. Patches Workbench, "
        "so it installs itself on the Amiga.",
        category=Category.LOOK,
        download=Download("util/boot/ToolsDaemon22.lha",
                          stage=STAGING + "/ToolsDaemon"),
        note="Its patch script is staged in Storage/Install, to run by hand.",
        run_by_hand=True,
        os_advice=(
            OsAdvice(on=('3.5', '3.9'),
                     why='It does not work with the workbench.library of 3.5 BoingBag 2 and later.',
                     source='https://aminet.net/util/boot/ToolsDaemon22.readme https://discmaster.textfiles.com/file/2003/AACD%2021.iso/AACD/Magazine/OS3.9/FAQ/compatibility.html'),
        ),
    ),

    # ------------------------------------------------------ look and feel
    Package(
        "iconlib", "PeterK's icon.library",
        "A far faster icon.library that also understands modern icon formats. "
        "Worth having on any machine, and the PiStorm renders them instantly.",
        category=Category.LOOK,
        #  Taken from a donor in preference, because a working system already
        #  has the pieces this needs arranged together: LoadModule to install
        #  it, and the workbench.library that goes with it.
        download=Download("util/libs/IconLib_46.4.lha",
                          (("IconLib_46.4/Libs/icon.library", "Libs"),
                           ("IconLib_46.4/ThirdParty/LoadResident/LoadResident",
                            "C"))),
        #  Nothing in S:User-Startup: see StartupSequenceEditor.  By the time
        #  that file runs, IPrefs has opened the ROM icon.library, and a
        #  library already in the system list cannot be replaced - the Amiga
        #  was asked and answered 40.1 with 51.4 sitting unused in LIBS:.
        note="Installed by LoadModule at the top of S:Startup-Sequence, which "
             "is the only point early enough to replace the one in ROM.",
        default=True,
        boot_library="icon.library",
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='Only PeterK\'s 68020 "TC" build (v51) works on 3.2; the 46.4 build installed here does not.',
                     source='https://www.amiga-news.de/en/news/AN-2021-06-00045-EN.html'),
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/libs/IconLib_46.4.readme'),
        ),
    ),
    Package(
        "magicmenu", "MagicMenu",
        "Turns the menu bar into a pop-up menu under the pointer, instead of a "
        "trip to the top of the screen.",
        category=Category.LOOK,
        download=Download("util/wb/MagicMenu_3.1.lha",
                          #  The icon comes from a drawer of its own, and
                          #  without one Workbench never starts the program.
                          #  Of the two sets the archive ships, DualPNG is a
                          #  PNG file with an .info name - an OS4 icon, which
                          #  Workbench 3.1 cannot read - so the classic one
                          #  is the only one that works here. It carries
                          #  DONOTWAIT and STARTPRI=80 already.
                          (("MagicMenu/WBStartup/MagicMenu", "WBStartup"),
                           ("MagicMenu/Icons/MagicWB/MagicMenu.info",
                            "WBStartup"))),
        default=True,
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/wb/MagicMenu_3.1.readme'),
        ),
        clashes=(
            Clash('freewheel',
                  why="MagicMenu's FAQ describes a lock-up with FreeWheel's Click2Front, and says to switch that feature off.",
                  source='https://raw.githubusercontent.com/jens-maus/magicmenu/master/docu/MagicMenu.guide'),
        ),
    ),
    Package(
        "visualprefs", "VisualPrefs",
        "Redraws window borders and gadgets - thin, flat, modern instead of "
        "the stock bevels. Patches the GUI, so it installs itself on the Amiga.",
        category=Category.LOOK,
        download=Download("util/wb/VisualPrefs.lha",
                          stage=STAGING + "/VisualPrefs"),
        note="Its Installer is staged in Storage/Install and run on the "
             "first boot, unless you chose otherwise.",
        default=True,
        os_advice=(
            OsAdvice(on=('3.2',),
                     why="VisualPrefs does not get on with the changes 3.2 made to Intuition - its author says so - and 3.2's own iconify gadget is not VisualPrefs-friendly.",
                     source='https://aminet.net/util/wb/VP-QuickFix.readme https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
            OsAdvice(on=('3.9',),
                     why='Window imagery is drawn corrupted unless the 1:1 aspect option in IControl is switched off.',
                     source='https://discmaster.textfiles.com/file/2003/AACD%2021.iso/AACD/Magazine/OS3.9/FAQ/compatibility.html'),
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/wb/VisualPrefs.readme'),
        ),
        clashes=(
            Clash('mcp',
                  why="VisualPrefs' guide says to switch off several of MCP's patches (FrameIHack, SysIHack, PropHack, CycleToMenu, NewGadTools), and that some combinations crash.",
                  source='https://aminet.net/util/wb/VisualPrefs.readme'),
            Clash('birdie',
                  why='They work together only with VisualPrefs\' "Don\'t optimize border rendering" on and the background pen set to 0, and VisualPrefs must start before IPrefs, Birdie after.',
                  source='https://aminet.net/util/wb/VisualPrefs.readme'),
            Clash('dopus5',
                  why='Its guide says Directory Opus can lock up at boot or when Workbench reopens, and to revert to the old semaphore system with the Special environment variable.',
                  source='https://aminet.net/util/wb/VisualPrefs.readme'),
        ),
    ),
    Package(
        "fullpalette", "FullPalette",
        "Locks down the Workbench palette so that opening a program cannot "
        "scramble your desktop colours. Matters most on a native screen.",
        category=Category.LOOK,
        native_only=True,
        download=Download("util/wb/FullPalette22.lha",
                          #  These two are the other way round from how they
                          #  read. The archive's own installer says it plainly:
                          #  "FPPrefs (the FullPalette daemon that is run in
                          #  the Startup-sequence)". FullPalette is the
                          #  *editor* - its strings are Palette Preferences,
                          #  Load, Save - and putting it in WBStartup opened
                          #  the palette editor on every single boot.
                          (("FullPalette/FPPrefs", "WBStartup"),
                           ("FullPalette/FullPalette", "Prefs"),
                           ("FullPalette/FullPalette.info", "Prefs")),
                          #  The daemon has no icon of its own in the
                          #  archive, and a program in WBStartup without one
                          #  is never started at all - so it borrows the
                          #  editor's under its own name.
                          rename=(("FullPalette/FullPalette.info",
                                   "WBStartup", "FPPrefs.info"),)),
        default=True,
        chipsets=(Chipset.OCS, Chipset.ECS, Chipset.AGA),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/wb/FullPalette22.readme'),
        ),
    ),
    Package(
        "newicons", "NewIcons",
        "Icons that redraw themselves in whatever palette the screen has. "
        "Patches the system, so it installs itself on the Amiga.",
        category=Category.LOOK,
        download=Download("util/wb/NewIcons46.lha", stage=STAGING + "/NewIcons"),
        note="Its Installer is staged in Storage/Install and run on the "
             "first boot, unless you chose otherwise.",
        role="default icons",
        os_advice=(
            OsAdvice(on=('3.5', '3.9'),
                     why='This AmigaOS shows NewIcons itself, and running NewIcons patches icon.library in a way that loses the newer icon features.',
                     source='https://www.codewiz.org/projects/amiga/V44_Changes/V44_Changes_guide/'),
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/wb/NewIcons46.readme'),
        ),
        clashes=(
            Clash('deficons',
                  why='NewIcons carries its own DefIcons, which DefIcons44 is a clone of, reading the same ENVARC:deficons.prefs - so both would run DefIcons twice.',
                  source='https://aminet.net/util/wb/NewIcons46.readme'),
        ),
    ),
    Package(
        "birdie", "Birdie",
        "Patterns in the window borders, which is most of what makes a "
        "Workbench look like somebody's rather than the factory's.",
        category=Category.LOOK,
        download=Download("util/wb/birdie2000.lha",
                          (("Birdie", "C"),
                           ("Patterns", "Prefs/Presets/Birdie"))),
        #  Its own documentation gives this line, and says it has to come
        #  after IPrefs - which is where package startup lines go anyway.
        #  "Run", not "C:Run". Run is one of the shell's ROM-internal
        #  commands and is not a file at all: AmigaOS 3.1 ships no C:Run, so
        #  the pathed form failed on every boot and Birdie never started.
        #  ClassicWB's own User-Startup says "Run >NIL: C:XpkMasterPrefs",
        #  which is the form that works.
        #
        #  The patterns have to be named on the line. Started without them
        #  Birdie draws nothing and opens its "About Birdie 2000" window
        #  instead, which is what greeted the user on every boot; the names
        #  come from what was installed rather than from here, because the
        #  archive decides what patterns it ships.
        startup=("Run >NIL: C:Birdie {patterns}",),
        #  One, not all seven. Birdie keeps each pattern in three versions -
        #  plain, shine and shadow - so handing it the whole drawer costs
        #  memory on a machine that has little, and gives every window a
        #  pattern picked at random, which is a patchwork rather than a look.
        startup_files=("patterns", "Prefs/Presets/Birdie", 1),
        note="Installed into C: with its patterns in Prefs/Presets/Birdie, "
             "and started from S:User-Startup with the first of them. The "
             "patterns are JPEGs and are loaded through datatypes, so a "
             "system with no JPEG datatype simply gets plain borders.",
        os_advice=(
            OsAdvice(on=('3.9',),
                     why='Run with NOICONBORDER or FLOODMASKWB it upsets the ReAction preferences editors.',
                     source='https://discmaster.textfiles.com/file/2003/AACD%2021.iso/AACD/Magazine/OS3.9/FAQ/compatibility.html'),
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/wb/birdie2000.readme'),
        ),
        clashes=(
            Clash('mcp',
                  why="Birdie's documentation says to switch off MCP's QuickDraw patch.",
                  source='https://aminet.net/util/wb/birdie2000.lha'),
            Clash('newicons',
                  why="Birdie's documentation says to use its own NOICONBORDER and switch off the one in NewIcons' preferences.",
                  source='https://aminet.net/util/wb/birdie2000.lha'),
        ),
    ),
    Package(
        "powerwindows", "PowerWindows",
        "Reshapes the window gadgets and borders, and can render icons the "
        "way later systems do.",
        category=Category.LOOK,
        #  It carries its own external routines and images and looks for them
        #  beside itself, so the drawer goes on whole rather than the one
        #  binary being lifted out of it.
        download=Download("util/misc/PowerWindows.lha",
                          stage="Utilities/PowerWindows"),
        note="Installed into Utilities/PowerWindows. Drag PowerWindows into "
             "WBStartup on the Amiga to have it run at every boot.",
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='AmigaOS 3.2 does this itself; its FAQ lists PowerWindows as no longer necessary.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/misc/PowerWindows.readme'),
        ),
        clashes=(
            Clash('magicmenu',
                  why='Its guide says shadows are sometimes not transparent with MagicMenu unless the MagicMenu_SH option is set, and that the program must be named MagicMenu.',
                  source='https://aminet.net/util/misc/PowerWindows.lha'),
        ),
    ),
    Package(
        "deficons", "DefIcons",
        "Gives every file an icon chosen from what it actually is. Without it "
        "a Workbench window shows programs and nothing else, which is most of "
        "why a stock 3.1 desktop looks so bare.",
        category=Category.LOOK,
        download=Download("util/wb/DefIcons44.lha",
                          (("DefIcons44/DefIcons44", "WBStartup"),
                           ("DefIcons44/DefIcons44.info", "WBStartup"),
                           ("DefIcons44/DefIconsPrefs", "Prefs"),
                           ("DefIcons44/deficons.prefs",
                            "Prefs/Env-Archive"))),
        default=True,
        role="default icons",
        os_advice=(
            OsAdvice(on=('3.2', '3.9'),
                     why='This AmigaOS starts its own DefIcons, so this would be a second, older one.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt',
                     provided=True),
            OsAdvice(below='3.2',
                     why='It needs AmigaOS 3.5 or newer.',
                     source='https://aminet.net/util/wb/DefIcons44.readme'),
        ),
        clashes=(
            Clash('scalos',
                  why='NewIcons\' guide says DefIcons will probably not work under a Workbench replacement such as Scalos.',
                  source='https://aminet.net/util/wb/NewIcons46.lha'),
        ),
    ),
    Package(
        "freewheel", "FreeWheel",
        "Mouse wheel support: scrolls the window under the pointer. Its "
        "absence is one of the first things anyone notices.",
        category=Category.LOOK,
        #  The 020 build, since a PiStorm is a 68040 - but installed under
        #  the plain name. A drive that brings its own FreeWheel keeps it in
        #  WBStartup under exactly that name, and leaving ours as
        #  "FreeWheel_020" put a second copy of the same commodity beside it
        #  rather than in place of it: two input handlers scrolling one
        #  window. Under the same name it displaces the older copy, which is
        #  what choosing the package asked for.
        download=Download("util/mouse/FreeWheel.lha",
                          (("FreeWheel/FreeWheel.cfg", "S"),),
                          rename=(("FreeWheel/FreeWheel_020", "WBStartup",
                                   "FreeWheel"),
                                  ("FreeWheel/FreeWheel_020.info", "WBStartup",
                                   "FreeWheel.info"))),
        default=True,
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='AmigaOS 3.2 handles the mouse wheel itself; its FAQ lists FreeWheel as no longer necessary.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
        ),
    ),
    Package(
        "clicktofront", "ClickToFront",
        "Click anywhere in a window to bring it to the front, instead of "
        "aiming for the depth gadget. Bryce Nesbitt's 1987 original asks "
        "before it patches, so it is put where you can run it rather than "
        "started at boot.",
        category=Category.LOOK,
        download=Download("util/mouse/ClickToFront.lha",
                          (("ClickToFront/ClickToFront",
                            "Utilities/ClickToFront"),
                           ("ClickToFront/ClickToFront.info",
                            "Utilities/ClickToFront"))),
        note="In Utilities/ClickToFront. Run it once per boot; it asks "
             "before installing its patch.",
    ),
    Package(
        "dockit", "Dock-It",
        "A dock along the edge of the screen to launch what you use most. "
        "Light enough for an OCS machine, unlike the start-menu sort.",
        category=Category.EXTRAS,
        download=Download("util/wb/Dock-It375.lha",
                          (("Dock-It", "Utilities/Dock-It"),
                           ("Dock", "Utilities/Dock-It/Dock"),
                           ("dock.cfg", "Utilities/Dock-It"))),
    ),
    Package(
        "visage", "Visage",
        "A picture viewer that handles the formats datatypes do not.",
        category=Category.EXTRAS,
        download=Download("gfx/show/Visage.lha", stage="Utilities/Visage"),
        note="Unpacked into Utilities/Visage, ready to run.",
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/gfx/show/Visage.readme'),
        ),
    ),
    Package(
        "sysinfo", "SysInfo",
        "What this Amiga actually is and how fast it goes - CPU, chipset, "
        "boards, and the benchmarks everyone quotes at each other.",
        category=Category.EXTRAS,
        #  Aminet still carries a patch for a guru in 4.0, which makes the
        #  package look unsafe at a glance. Its own history records the fix
        #  twice over - "68040 non FPU guru fixed" in 4.3 and "68040/68060
        #  non FPU guru fixed, again!" in 4.4 - and 4.4 is what this address
        #  serves, so the patch is not needed. (This note used to add that a
        #  PiStorm is the FPU-less 68040 that bug needs. It is not; taking
        #  the current release is the right choice regardless.)
        download=Download("util/moni/SysInfo.lha", stage="Utilities/SysInfo"),
        note="Unpacked into Utilities/SysInfo, ready to run.",
    ),
    Package(
        "xsysinfo", "xSysInfo",
        "An open source rewrite of SysInfo: CPU, chipset, boards and "
        "system software, memory, floppy and disk speeds, and a report that "
        "can be written to a file from the Shell.",
        category=Category.EXTRAS,
        #  BSD 2-Clause. Its installer copies the program, its icons, the
        #  translations and the licences into one drawer, and identify.library
        #  to LIBS:. The library comes from the identify package instead,
        #  which is the newer build.
        download=Download(
            "util/moni/xSysInfo.lha",
            (("xSysInfo-0.12.0/xSysInfo", "Utilities/xSysInfo"),
             ("xSysInfo-0.12.0/xSysInfo.info", "Utilities/xSysInfo"),
             ("xSysInfo-0.12.0/Catalogs", "Utilities/xSysInfo/Catalogs"),
             ("xSysInfo-0.12.0/readme.txt", "Utilities/xSysInfo"),
             ("xSysInfo-0.12.0/readme.txt.info", "Utilities/xSysInfo"),
             ("xSysInfo-0.12.0/LICENSE", "Utilities/xSysInfo"),
             ("xSysInfo-0.12.0/Identify.LICENSE", "Utilities/xSysInfo")),
            #  The archive's drawer icon, which the drawer takes its name
            #  from.
            rename=(("xSysInfo-0.12.0.info", "Utilities",
                     "xSysInfo.info"),)),
        requires=("identify",),
        note="In Utilities/xSysInfo, ready to run. It does not replace "
             "SysInfo, and the two can both be on a card.",
        evidence=("Utilities/xSysInfo/xSysInfo",),
    ),
    Package(
        "snoopdos", "SnoopDos",
        "Shows what a program is looking for and failing to find. The first "
        "thing to reach for when something will not start.",
        category=Category.EXTRAS,
        download=Download("util/moni/SnoopDos.lha",
                          stage="Utilities/SnoopDos"),
        note="Unpacked into Utilities/SnoopDos, ready to run.",
    ),
    Package(
        "adfdevice", "ADF Device",
        "Mount an .adf file as a floppy drive and read it like a disk, "
        "without writing it to real media. Insert one, and AD0: appears on "
        "Workbench.",
        category=Category.FILES,
        download=Download(
            "disk/misc/ADF_Device.lha",
            #  adf.device and its mountlist have to be in DEVS: together: the
            #  scripts mount "from devs:adf.ml", and the device is what that
            #  mountlist names.
            (("ADF_Device_v1.3/adf.device", "Devs"),
             ("ADF_Device_v1.3/ADF.ml", "Devs"),
             ("ADF_Device_v1.3/InsertDisk", "C"),
             ("ADF_Device_v1.3/RemoveDisk", "C"),
             ("ADF_Device_v1.3/Insert.script", "Utilities/ADF_Device"),
             ("ADF_Device_v1.3/Remove.script", "Utilities/ADF_Device"),
             ("ADF_Device_v1.3/ADF_Device.guide", "Utilities/ADF_Device"),
             ("ADF_Device_v1.3/ADF_Device.guide.info",
              "Utilities/ADF_Device")),
            #  The archive has no Workbench front end at all: its own scripts
            #  want a Shell and a filename. This one asks for the file with
            #  RequestFile and then hands over to theirs, so it works by
            #  double click - and it is part of this package, not a loose
            #  extra, because it is no use without the device beside it.
            write=(Written("MountADF", "Utilities/ADF_Device",
                           MOUNT_ADF_SCRIPT),),
            #  ...and the icon that makes double clicking it run it. IconX is
            #  Workbench's script runner; the guide's own icon is borrowed
            #  and retargeted, because an invented one would have no image.
            retool=(("ADF_Device_v1.3/ADF_Device.guide.info",
                     "Utilities/ADF_Device", "MountADF.info", "IconX"),)),
        note="Bjoern Fuglsang's adf.device goes into DEVS: with its "
             "mountlist, and Utilities/ADF_Device holds MountADF - double "
             "click it, pick an .adf, pick a unit, and the disk appears on "
             "Workbench as AD0:. Sixteen units are mountable.",
    ),
    Package(
        "reqtools", "ReqTools",
        "The file and font requesters a great deal of Amiga software asks "
        "for by name. Nothing shows without it.",
        category=Category.SYSTEM,
        download=Download("util/libs/ReqToolsUsr.lha",
                          (("ReqTools/libs/reqtools.library", "Libs"),)),
        #  Fetched rather than assumed. Most prepared drives carry a copy,
        #  but a card must not be built out of what the source image happened
        #  to hold: build on a drive without one and the virus killer opens
        #  no requester and looks broken.
        support_only=True,
        note="Installed into LIBS: for the software that needs it.",
    ),
    Package(
        "xvs", "xvs.library",
        "The virus recognition and disinfection engine every current Amiga "
        "virus killer shares. This is the part that has to be recent.",
        category=Category.SYSTEM,
        download=Download("util/virus/xvslibrary.lha",
                          (("xvs/libs/xvs.library", "Libs"),)),
        support_only=True,
        note="Version 33.49, published April 2025 - the most recently "
             "updated piece of Amiga software on this card.",
    ),
    Package(
        "virusz", "VirusZ III",
        "The virus killer. Checks memory, boot blocks, files and the "
        "contents of archives, and is the last one still being maintained.",
        category=Category.EXTRAS,
        download=Download(
            "util/virus/VirusZ.lha",
            #  Placed file by file rather than unpacked whole: the archive
            #  also carries a MorphOS icon and PGP signatures, which are not
            #  wanted on the card.
            (("VirusZ/VirusZ", "Utilities/VirusZ"),
             ("VirusZ/VirusZ.info", "Utilities/VirusZ"),
             ("VirusZ/VirusZ.doc", "Utilities/VirusZ"),
             ("VirusZ/VirusZ.doc.info", "Utilities/VirusZ"),
             #  The archive's own top level icon, which becomes the drawer's.
             ("VirusZ.info", "Utilities")),
        ),
        #  The scanner is not in the program: it is in xvs.library, which is
        #  why that is updated on its own and why this is worth having at all.
        #  ReqTools is what it opens its file requester with.
        requires=("xvs", "reqtools"),
        note="Version 1.04, installed into Utilities/VirusZ and ready to "
             "run. Not started at boot: it is a checker to reach for, and a "
             "resident memory watcher costs a card that has no memory to "
             "spare. Its scanner, xvs.library, comes with it.",
    ),
    Package(
        "ahi", "AHI",
        "The Amiga's standard audio interface. Programs ask AHI for sound "
        "instead of driving Paula themselves, so they share the hardware "
        "rather than fighting over it, and a stock machine gets 14-bit "
        "output instead of 8.",
        category=Category.MEDIA,
        #  Only the prefs program needs it, but it is the only way to choose
        #  a mode afterwards. The BGUI build would avoid the dependency; it
        #  was passed over because its bgui.library carries floating point
        #  instructions, reasoning that no longer holds now that a PiStorm is
        #  known to have an FPU. The choice is unaffected - MUI is on the
        #  card anyway - so it is left alone rather than churned.
        requires=("mui",),
        download=Download(
            "driver/audio/ahiusr_4.18.lha",
            #  What the archive's own installer copies, minus the drivers for
            #  sound cards this machine has not got. The plain ahi.device is
            #  the 68020+ build, which is what Emu68 presents; none of these
            #  binaries contains a floating point instruction.
            (("AHI/User/Devs/ahi.device", "Devs"),
             ("AHI/User/Devs/AHI/paula.audio", "Devs/AHI"),
             ("AHI/User/Devs/AudioModes/PAULA", "Devs/AudioModes"),
             #  The AUDIO: handler and its mountlist go together: ClassicWB's
             #  Startup-Sequence mounts DEVS:DOSDrivers/~(#?.info), so a
             #  driver shipped without its handler is a boot-time error.
             ("AHI/User/Devs/DOSDrivers/AUDIO", "Devs/DOSDrivers"),
             ("AHI/User/Devs/DOSDrivers/AUDIO.info", "Devs/DOSDrivers"),
             ("AHI/User/L/AHI-Handler", "L"),
             ("AHI/User/C/AddAudioModes", "C"),
             ("AHI/User/Prefs/AHI.info", "Prefs"),
             ("AHI/User/Help/ahi.guide", STAGING + "/AHI")),
            #  The archive keeps two prefs programs side by side; the one
            #  that lands has to be called AHI for its icon to find it.
            rename=(("AHI/User/Prefs/AHI_MUI", "Prefs", "AHI"),),
            #  AHI chooses no mode until AHI Prefs has been saved once, and
            #  until then whatever plays through it is silent or says so.
            made=(Made("AHI/User/Devs/AudioModes/PAULA", "ahi.prefs",
                       "Prefs/Env-Archive/Sys",
                       lambda source, _chosen: ahi.prefs_from(source)),)),
        note="Installed, not staged: ahi.device and the Paula driver go "
             "straight into DEVS:, and AHI Prefs into Prefs, already saved "
             "with a Paula 14-bit stereo++ mode on every unit. Only the "
             "Paula driver is copied - the Toccata and Delfina drivers are "
             "for sound cards this machine has not got.",
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/driver/audio/ahiusr_4.18.readme'),
        ),
    ),
    Package(
        "amplifier", "AMPlifier",
        "A multiformat audio player: modules, MP3 and the rest, with skins.",
        category=Category.MEDIA,
        download=Download("mus/play/AMPlifier.lha", stage="Audio/AMPlifier"),
        note="Unpacked into Audio/AMPlifier, ready to run.",
    ),
    Package(
        "hippoplayer", "HippoPlayer",
        "The classic lightweight module player, small enough to leave "
        "running while something else works.",
        category=Category.MEDIA,
        download=Download("mus/play/hippoplayer.lha",
                          (("HippoPlayer", "Audio/HippoPlayer"),
                           ("HippoSupport", "Audio/HippoSupport"))),
    ),
    Package(
        "digibooster", "DigiBooster 1.7",
        "An eight channel tracker, the full version rather than a demo.",
        category=Category.MEDIA,
        download=Download("mus/edit/DigiBooster1_7.lha",
                          stage="Audio/DigiBooster"),
        note="Unpacked into Audio/DigiBooster, ready to run.",
    ),
    Package(
        "scalos", "Scalos",
        "A complete Workbench replacement. Handsome, and hungry: worth it on "
        "AGA or an RTG screen, a poor trade on a plain OCS desktop. Aminet's "
        "copy is 1.2b from 2000, which is old - the maintained Scalos is not "
        "on Aminet.",
        category=Category.LOOK,
        #  Aminet's is 1.2b from April 2000 and is the newest there under
        #  that name; the maintained Scalos lives elsewhere. Said plainly so
        #  nobody assumes ticking this brings a current one.
        download=Download("util/wb/Scalos.lha", stage=STAGING + "/Scalos"),
        chipsets=(Chipset.AGA,),
        or_rtg=True,
        #  One of the few things that genuinely cannot be installed from here:
        #  its script picks between three builds of every module for the
        #  machine it finds, and replacing the desktop half-way is how a card
        #  stops booting.
        note="Unpacked into Storage/Install/Scalos, and its Install.Scalos "
             "is run on the first boot unless you chose otherwise: it "
             "chooses between three "
             "builds of each module for the machine it finds, which cannot "
             "be decided from here. Check the version first if your drive "
             "already carries Scalos - Aminet's is 1.2b from February 2000, "
             "and ClassicWB FULL ships 1.2d from January 2001, so running "
             "this installer over it is a step backwards.",
        default=True,
        evidence=("C/Scalos",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/wb/Scalos.readme'),
        ),
        clashes=(
            Clash('mcp',
                  why="Scalos installs a newer mcpgfx.library that its guide says is not compatible with MCP 1.30, and it breaks MCP's SysIHack.",
                  source='https://aminet.net/util/wb/Scalos.lha'),
            Clash('newicons',
                  why='Its guide says the NewIcons patch stops left-out icons being transparent, and to remove it.',
                  source='https://aminet.net/util/wb/Scalos.lha'),
        ),
    ),

    # ------------------------------------------------------------- speed
    Package(
        "fblit", "FBlit",
        "Moves Workbench's drawing off the Amiga's blitter and into fast RAM, "
        "which is where a PiStorm's speed actually lives. The single biggest "
        "win for a native Workbench with more than a few colours.",
        category=Category.SPEED,
        native_only=True,
        download=Download("util/boot/fblit.lha",
                          (("FBlit/FBlit", "C"),
                           ("FBlit/fblit.library", "Libs"))),
        startup=("C:FBlit >NIL:",),
        default=True,
        chipsets=(Chipset.OCS, Chipset.ECS, Chipset.AGA),
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='The AmigaOS 3.2 FAQ advises against it: it makes the system unstable.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
        ),
        clashes=(
            Clash('picasso96',
                  why="PeterK's icon.library manual says never to install FBlit with a Picasso96 driver: Picasso96 already does FBlit's job, and FBlit does nothing for an RTG screen.",
                  source='https://aminet.net/util/libs/IconLib_46.4.lha'),
            Clash('birdie',
                  why="Its guide says FBlit with Birdie raises stack use enough to crash some software, which a stack-raising tool such as StackAttack deals with.",
                  source='https://aminet.net/util/boot/fblit.lha'),
        ),
    ),
    Package(
        "ftext", "FText",
        "The companion to FBlit that does the same for text rendering.",
        category=Category.SPEED,
        native_only=True,
        download=Download("util/boot/FText.lha", (("FText", "C"),)),
        #  Its readme says it works only with FBlit v3 or newer running, and
        #  to start it after FBlit.
        requires=("fblit",),
        startup=("C:FText >NIL:",),
        default=True,
        chipsets=(Chipset.OCS, Chipset.ECS, Chipset.AGA),
        os_advice=(
            OsAdvice(on=('3.2',),
                     why='It runs on FBlit, which the AmigaOS 3.2 FAQ advises against because it makes the system unstable.',
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
        ),
    ),
    Package(
        "picasso96", "Picasso96",
        "The RTG subsystem. Only useful where there is an RTG display to draw "
        "on - the Pi's HDMI output.",
        category=Category.HARDWARE,
        download=Download(
            "driver/video/Picasso96.lha",
            #  Installed from its own archive, not assembled out of whatever
            #  the source drive happened to carry. RTG used to depend on the
            #  imported system having a Picasso96 monitor to adapt: build on
            #  a distribution without one - ClassicWB has none - and the card
            #  came out with VideoCore.card in LIBS: and nothing able to load
            #  it, which is a feature that works or does not depending on
            #  where the drive came from.
            (("Picasso96Install", STAGING + "/Picasso96"),
             ("Picasso96Install/Libs/Picasso96API.library", "Libs"),
             #  rtg.library is the RTG subsystem itself, and it was missing.
             #  DEVS:Monitors/Picasso96 is run by S:Startup-Sequence and the
             #  string inside that binary is "picasso96/rtg.library", opened
             #  relative to LIBS: - so a card with the monitor, the settings
             #  and the board driver but no rtg.library asked for a library
             #  that was not there on every boot, and had no RTG screen.
             #  Only fastlayers was being copied out of this drawer; the
             #  archive's own installer copylibs all three of these to
             #  SYS:Libs/Picasso96, unconditionally.
             ("Picasso96Install/Libs/Picasso96/rtg.library",
              "Libs/Picasso96"),
             ("Picasso96Install/Libs/Picasso96/fastlayers.library",
              "Libs/Picasso96"),
             ("Picasso96Install/Libs/Picasso96/emulation.library",
              "Libs/Picasso96"),
             ("Picasso96Install/Devs/Monitors/Picasso96", "Devs/Monitors"),
             ("Picasso96Install/Prefs/Picasso96Mode", "Prefs"),
             ("Picasso96Install/Prefs/Picasso96Mode.info", "Prefs")),
            #  The archive ships one settings file per monitor frequency and
            #  its installer asks which. Emu68's output is HDMI, so the most
            #  permissive of them is the one that does not needlessly cut the
            #  mode list short.
            rename=(("Picasso96Install/Devs/Picasso96Settings.64", "Devs",
                     "Picasso96Settings"),),
            #  The monitor's icon is how Picasso96 is told which board to
            #  drive, and the archive ships it blank. Emu68's VideoCore is not
            #  an autoconfig board, so nothing can find it by looking; it has
            #  to be named.
            tooltypes=(("Picasso96Install/Devs/Monitors/Picasso96.info",
                        "Devs/Monitors", "Picasso96.info",
                        (f"BOARDTYPE={EMU68_BOARD}",)),)),
        #  Its own installer calls the V43 picture.datatype "absolutely
        #  required" and installs it over anything older than V44 - which is
        #  Workbench 3.1's alone; every later system's is kept as the newer.
        requires=("picturedt43",),
        rtg_only=True,
        #  Choosing an RTG display *is* choosing Picasso96: it is the RTG
        #  subsystem, and Emu68's driver is a card for it. Leaving it to be
        #  ticked separately meant asking for the Pi's HDMI output and being
        #  handed a card with no screen modes to show on it.
        essential=True,
        note="Installed, not staged: Picasso96API.library, its own monitor "
             "and settings, with Emu68's VideoCore driver as the board. The "
             "full archive is still in Storage/Install if you want the "
             "datatypes and painting-program drivers as well.",
        run_by_hand=True,
        default=True,
        evidence=("Libs/Picasso96",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/driver/video/Picasso96.readme'),
        ),
    ),

    # -------------------------------------------------------- networking
    Package(
        "wifipi", "The Pi's WiFi as an Amiga network card",
        "Emu68's own driver for the wireless chip on the Pi, so the Amiga "
        "has something for a TCP/IP stack to talk to. The network it joins "
        "is the one set on the Emu68 step; the firmware for every Pi model "
        "is installed with it.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  Where the network device used to come from was a donor's
        #  vlink.device, which is the PiStorm firmware's emulated Ethernet
        #  and is not published anywhere this can fetch. Emu68's own release
        #  carries a driver for the hardware the Pi actually has.
        download=Download(
            EMU68_TOOLS,
            (("Emu68-WiFi/Devs/Networks/wifipi.device", "Devs/Networks"),
             ("Emu68-WiFi/Devs/Firmware", "Devs/Firmware"),
             ("WaitUntilConnected/WaitUntilConnected", "C")),
            #  Every interface template a TCP/IP stack ships is for somebody
            #  else's hardware, so the card gets one describing the device
            #  installed here. It lives with the device rather than with the
            #  stack because it is a description of the device: whichever
            #  stack is on the card reads the same drawer, and a card with two
            #  network cards needs a file for each of them.
            #  Which interface carries a static address is decided here: the
            #  wired socket when the card has one, and this one when not.
            #  Beside the socket this file always asks for a lease.
            write=(Written("wifipi", "Devs/NetInterfaces",
                           "# Written by the PiStorm imager.\n"
                           "# The Pi's own WiFi, as installed by the"
                           " network card package.\n"
                           "device=wifipi.device\n"
                           "unit=0\n"
                           "{net_if_sana}"
                           "requiresinitdelay=no\n",
                           #  A stack that carries one interface at a time,
                           #  with a wired socket on the same card: it would
                           #  bring up whichever of the two files it happened
                           #  to read first and skip the other in silence.
                           #  The template for writing this one by hand is on
                           #  the card, in Storage/NetInterfaces.
                           not_with=("aminetxduo", "genet", "lwip"),
                           because="the stack installed here carries one "
                                   "interface at a time and the wired socket "
                                   "is the faster of the two"),
                   Written("wifipi", "Devs/NetInterfaces",
                           "# Written by the PiStorm imager.\n"
                           "# The Pi's own WiFi, as installed by the"
                           " network card package.\n"
                           "device=wifipi.device\n"
                           "unit=0\n"
                           "configure=dhcp\n"
                           "requiresinitdelay=no\n",
                           only_with=("genet",),
                           not_with=("aminetxduo", "lwip")),
                   #  lwip-amiga's own keys, with the socket absent: this is
                   #  the one interface the stack carries.
                   Written("wifipi", "Devs/NetInterfaces",
                           "; Written by the PiStorm imager.\n"
                           "; The Pi's own WiFi, as installed by the"
                           " network card package.\n"
                           "DEVICE=wifipi.device\n"
                           "UNIT=0\n"
                           "{net_if_lwip}",
                           only_with=("lwip",),
                           not_with=("genet", "aminetxduo")),
                   #  AmiNetXDuo looks a bare driver name up in Devs: and
                   #  the driver is in Devs/Networks, so the file names the
                   #  path. It brings up every interface in the drawer, the
                   #  wired one first by its priority.
                   Written("wifipi", "Devs/NetInterfaces",
                           "; Written by the PiStorm imager.\n"
                           "; The Pi's own WiFi, as installed by the"
                           " network card package.\n"
                           "DEVICE=DEVS:Networks/wifipi.device\n"
                           "UNIT=0\n"
                           "{net_if_netx}",
                           only_with=("aminetxduo",),
                           not_with=("genet",)),
                   Written("wifipi", "Devs/NetInterfaces",
                           "; Written by the PiStorm imager.\n"
                           "; The Pi's own WiFi, as installed by the"
                           " network card package.\n"
                           "DEVICE=DEVS:Networks/wifipi.device\n"
                           "UNIT=0\n"
                           "CONFIGURE=DHCP\n",
                           only_with=("aminetxduo", "genet"))),
            source="the Emu68-tools release"),
        #  No wait for the link at boot. Emu68's WaitUntilConnected was run
        #  here before the stack, and booted where the WiFi cannot come up -
        #  in an emulator, or on a card whose network was never set - it
        #  waited for ever instead of giving up after the minute its README
        #  promises, and the machine never reached Workbench. It is in C: for
        #  a script that wants it.
        note="Needs the WiFi network filled in on the Emu68 step: the driver "
             "reads the same wpa_supplicant.conf the Pi is given.",
        default=True,
        emu68_only=True,
        drives_wifi=True,
    ),

    Package(
        "roadshow", "Roadshow (TCP/IP stack)",
        "The TCP/IP stack most PiStorm machines run. It installs its own "
        "bsdsocket.library, which is what the browsers, the FTP clients and "
        "the IRC clients open, so nothing here can reach a network without a "
        "stack of some kind.",
        category=Category.NETWORK,
        #  APC&TCP publish the demo through a page that serves it only to a
        #  browser, so there is no address this can fetch.  The archive has
        #  to be put in the cache by hand, and the build says so when it is
        #  not there rather than quietly leaving the card without a stack.
        download=Download("Roadshow-Demo-1.15.lha", merge=True,
                          stage=STAGING + "/Roadshow", manual=True,
                          source="http://roadshow.apc-tcp.de/ "
                                 "(Download, then Demoversion)",
                          #  Roadshow's own S/User-Startup is four lines meant
                          #  to be added to the card's, not to replace it.
                          #  The routes and name_resolution files are made
                          #  from the archive's, with the gateway and DNS
                          #  servers that were set added.
                          skip=("S/User-Startup", "Devs/Internet/routes",
                                "Devs/Internet/name_resolution"),
                          made=(Made("Workbench/Devs/Internet/routes",
                                     "routes", "Devs/Internet",
                                     lambda source, _chosen, values:
                                     netconf.appended(
                                         source.read_bytes(),
                                         values.get(netconf.ROUTES, "")),
                                     with_settings=True),
                                Made("Workbench/Devs/Internet/"
                                     "name_resolution",
                                     "name_resolution", "Devs/Internet",
                                     lambda source, _chosen, values:
                                     netconf.appended(
                                         source.read_bytes(),
                                         values.get(netconf.NAMESERVERS, "")),
                                     with_settings=True))),
        #  Two TCP/IP stacks on one card is not a preference: the second one
        #  replaces the first one's bsdsocket.library and eight of its
        #  commands, and there is no undo.
        role=ROLE_TCP_IP_STACK,
        #  The lines Roadshow's installer would have added to User-Startup.
        startup=("IF EXISTS S:Network-Startup",
                 "   Execute S:Network-Startup",
                 "EndIF"),
        note="The free demo is the full stack with each network session "
             "limited to 15 minutes; the unlimited version is sold by "
             "APC&TCP. Roadshow does put bsdsocket.library in LIBS:, so on a "
             "card that also runs WHDLoad games, add C:NetShutdown to "
             "S:WHDLoad-Startup to take the stack down while a game runs.",
        default=True,
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://www.amiga-news.de/en/news/AN-2016-09-00029-EN.html'),
        ),
    ),
    Package(
        "amissl", "AmiSSL 5",
        "TLS for the Amiga. Without it almost nothing on the modern web will "
        "answer.",
        category=Category.NETWORK,
        #  Laid out as its own installer lays it out on AmigaOS 3 when asked
        #  for a self-contained install: one AmiSSL drawer holding the
        #  libraries, the OpenSSL command, its settings and the certificate
        #  authorities, found through the AmiSSL: assign. It used to be
        #  staged for that installer to be run by hand, and until it was,
        #  everything that asks for it - YAM, NetSurf, AmiGemini - failed.
        download=Download(
            "util/libs/AmiSSL-v5-OS3.lha",
            (("Libs/AmigaOS3/amisslmaster.library", AMISSL + "/Libs"),
             ("C/AmigaOS3/OpenSSL", AMISSL),
             ("C/openssl.cnf", AMISSL),
             ("C/CA.pl", AMISSL),
             ("C/tsget.pl", AMISSL),
             ("Certs", AMISSL + "/Certs"),
             ("Doc/AmiSSL.doc", AMISSL),
             ("Doc/OpenSSL.doc", AMISSL)),
            cpu_items=tuple(
                (cpu.value, f"Libs/AmigaOS3/AmiSSL/{build}",
                 AMISSL + "/Libs/AmiSSL")
                for cpu, build in ((Cpu.M68020, "68020-40"),
                                   (Cpu.M68030, "68020-40"),
                                   (Cpu.M68040, "68020-40"),
                                   (Cpu.M68060, "68060")))),
        #  What its installer adds to User-Startup for that install.
        startup=(f"Assign AmiSSL: SYS:{AMISSL}",
                 "If Exists AmiSSL:Libs",
                 "  Assign LIBS: AmiSSL:Libs ADD",
                 "EndIf",
                 "Path AmiSSL: ADD"),
        evidence=(AMISSL + "/Libs/amisslmaster.library",),
        default=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/libs/AmiSSL-v5-OS3.readme'),
        ),
    ),
    Package(
        "amissl6", "AmiSSL 6",
        "AmiSSL 6 on OpenSSL 4.1, added on top of AmiSSL 5: TLS 1.3, "
        "encrypted client hello and the current security fixes, for programs "
        "built for AmiSSL 6. Programs built for AmiSSL 5 keep working.",
        category=Category.NETWORK,
        #  Laid out as AmiSSL 5 is and found through the same assign, which
        #  AmiSSL 5's startup lines already set up. The release carries
        #  only the OpenSSL 4.1 library and says that earlier libraries in
        #  the drawer are to be kept, so it needs AmiSSL 5 beside it. Where
        #  both carry a file, the newer copy is the one installed.
        download=Download(
            "https://github.com/jens-maus/amissl/releases/download/6.2/"
            "AmiSSL-6.2-OS3.lha",
            (("Libs/AmigaOS3/amisslmaster.library", AMISSL + "/Libs"),
             ("C/AmigaOS3/OpenSSL", AMISSL),
             ("C/openssl.cnf", AMISSL),
             ("C/CA.pl", AMISSL),
             ("C/tsget.pl", AMISSL),
             ("Certs", AMISSL + "/Certs"),
             ("Doc/AmiSSL.doc", AMISSL),
             ("Doc/OpenSSL.doc", AMISSL)),
            cpu_items=tuple(
                (cpu.value, f"Libs/AmigaOS3/AmiSSL/{build}",
                 AMISSL + "/Libs/AmiSSL")
                for cpu, build in ((Cpu.M68020, "68020-40"),
                                   (Cpu.M68030, "68020-40"),
                                   (Cpu.M68040, "68020-40"),
                                   (Cpu.M68060, "68060")))),
        requires=("amissl",),
        evidence=(AMISSL + "/Libs/AmiSSL/amissl_v41x.library",),
        note="Off by default. It is added on top of AmiSSL 5: choose it for "
             "programs built for AmiSSL 6, such as recent browsers and "
             "media players. Programs built for AmiSSL 5 keep working.",
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://github.com/jens-maus/amissl/releases/tag/6.2'),
        ),
    ),
    Package(
        "netsurf", "NetSurf",
        "A browser that renders modern HTML and CSS, and the most usable one "
        "on 68k hardware. It wants a big screen and plenty of memory, so on "
        "an OCS or ECS machine watching its own video, AWeb is the lighter "
        "choice.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  Its drawer whole, as the archive has it - and the usergroup.library
        #  it opens at start-up into LIBS: as well. The archive keeps it in
        #  its own Libs drawer, where AmigaOS never looks, and a TCP/IP stack
        #  that does not bring one (lwip-amiga does not; Roadshow does) left
        #  NetSurf stopping with "usergroup.library could not be initialized".
        download=Download("comm/www/netsurf-m68k.lha",
                          (("NetSurf", "Internet/NetSurf"),
                           ("NetSurf/Libs/usergroup.library", "Libs"))),
        requires=("mui",),
        note="Unpacked into Internet/NetSurf, ready to run.",
        default=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/comm/www/netsurf-m68k.readme'),
        ),
    ),
    Package(
        "amelinium", "Amelinium",
        "A browser with its own HTML, CSS and JavaScript engine, written for "
        "the Amiga rather than ported to it: tabs, forms, pictures, video "
        "and PDF files, with optional plugins for ad blocking, WebP and AVIF "
        "pictures and saved logins. It draws on a plain Workbench screen or "
        "on one of its own, and needs no MUI.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  One archive holding a build for every system the author supports.
        #  The 68k builds with JavaScript are the ones placed: the plain 68000
        #  build and the Kickstart 1.3 one have no script engine, and a card
        #  here always has a 68020 or better. The 040 and 060 builds use the
        #  FPU, which Emu68 provides and a 68EC040 or 68LC040 does not.
        #  The program carries its icon, the catalogues for the interface
        #  languages, the PDF viewer the JavaScript builds open PDF files
        #  with, and the licence of each library compiled into it.
        download=Download(
            "comm/www/Amelinium.lha",
            (("Amelinium.readme", "Internet/Amelinium"),
             ("Catalogs", "Internet/Amelinium/Catalogs"),
             ("pdfjs", "Internet/Amelinium/pdfjs"))
            + tuple((name, "Internet/Amelinium/Licences")
                    for name in AMELINIUM_LICENCES),
            cpu_items=tuple(
                entry
                for cpu, build in ((Cpu.M68020, "Amelinium_020_JS"),
                                   (Cpu.M68030, "Amelinium_020_JS"),
                                   (Cpu.M68040, "Amelinium_040_JS"),
                                   (Cpu.M68060, "Amelinium_060_JS"))
                for entry in ((cpu.value, build, "Internet/Amelinium"),
                              (cpu.value, build + ".info",
                               "Internet/Amelinium"))),
            source="https://aminet.net/comm/www/Amelinium.readme"),
        #  HTTPS goes through AmiSSL 5 or 6, whichever is newer on the card;
        #  without it only http:// pages load. Its readme asks for
        #  bsdsocket.library version 4.
        requires=("amissl",),
        needs_cpu=Cpu.M68020,
        note="Installed into Internet/Amelinium: the build for the card's "
             "processor, with JavaScript. Page scripts are off until a site "
             "is allowed, because one advertising bundle can use all the "
             "memory. HTTPS is encrypted but the server's certificate is "
             "checked only if Verify certificates is switched on in "
             "Settings. The first run with TrueType text fetches its fonts "
             "from the network. The archive gives no licence for the "
             "program, so it is fetched from Aminet when the card is built "
             "and never bundled.",
        evidence=("Internet/Amelinium/Amelinium.readme",),
        os_advice=(
            OsAdvice(below='2.4',
                     why='It needs AmigaOS 2.04 or newer.',
                     source='https://aminet.net/comm/www/Amelinium.readme'),
        ),
    ),
    Package(
        "aweb", "AWeb APL",
        "The browser an OCS or ECS machine can actually run. It draws on a "
        "plain Workbench screen in as little as 2 MB, where a modern renderer "
        "needs an RTG screen and much more of both.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  Installed, not staged. Its own Installer script does two things -
        #  copy this drawer, and add an "Assign AWEB_APL:" line to
        #  S:User-Startup - and both are done here, so the browser is ready to
        #  run rather than ready to install.
        #
        #  Programs/AWeb_APL is where its installer puts it by default, and
        #  ClassicWB's own User-Startup already assigns AWEB_APL: to exactly
        #  that path - so a card built on that distribution finds the browser
        #  the distribution was expecting, rather than a second copy elsewhere.
        download=Download("comm/www/aweb3.5.09_68k_20070721.lha",
                          #  The drawer's contents go into the drawer; its icon
                          #  goes beside it, or Workbench shows nothing there.
                          (("AWeb_APL", "Programs/AWeb_APL"),
                           ("AWeb_APL.info", "Programs"))),
        #  Guarded, and written whether or not the drive brought its own line:
        #  a card built from floppies has no such assign, and assigning twice
        #  to the same path costs nothing.
        startup=("IF EXISTS SYS:Programs/AWeb_APL",
                 "   Assign >NIL: AWEB_APL: SYS:Programs/AWeb_APL",
                 "EndIF"),
        note="Installed into Programs/AWeb_APL with its AWEB_APL: assign "
             "added to S:User-Startup, ready to run.",
        default=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/comm/www/aweb3.5.09_68k_20070721.readme'),
        ),
    ),
    Package(
        "amftp", "AmFTP",
        "An FTP client, which is still how most Amiga file transfer is done.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        download=Download("comm/tcp/AmFTP191.lha", stage="Internet/AmFTP"),
        requires=("mui",),
        note="Unpacked into Internet/AmFTP, ready to run.",
    ),
    Package(
        "wookiechat", "WookieChat",
        "An IRC client.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        download=Download(
            "comm/irc/WookieChat2.11_OS3.lha",
            #  Its installer copies these into the system drawers; the
            #  program cannot open a window without the MUI classes, and
            #  cannot decode anything it is sent without codesets.
            #  Its installer also copies codesets.library and a 2008 set of
            #  NList and BetterString classes into the system drawers. Those
            #  classes landed in SYS:Libs/MUI, which LIBS: searches before
            #  MUI's own drawer, so they shadowed the newer ones every other
            #  MUI program was installed with. The shared packages carry
            #  the same libraries at their current versions instead.
            (("WookieChat2.11_OS3_Installer", "Internet/WookieChat"),)),
        requires=("mui", "mcc_nlist", "mcc_betterstring", "codesets"),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/comm/irc/WookieChat2.11_OS3.readme'),
        ),
    ),

    Package(
        "amitimekeeper", "AmiTimeKeeper (network time)",
        "Keeps the Amiga's clock right from the internet's time servers, "
        "quietly, as a commodity. It starts before the network is up and "
        "sets the clock as soon as there is one.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        download=Download(
            "util/cdity/AmiTimeKeeper.lha",
            (("TimeKeeper.guide", "Utilities/AmiTimeKeeper"),
             ("TimeKeeper.readme", "Utilities/AmiTimeKeeper"),
             #  The archive's top-level icon has no tool types. Its
             #  Icons/std copy carries DONOTWAIT, which stops a commodity
             #  started from WBStartup holding up the boot.
             ("Icons/std/TimeKeeper.info", "Utilities/AmiTimeKeeper")),
            #  One binary per processor, as its installer asks which Amiga
            #  it is on and copies that build over. Emu68 is a 68040.
            rename=(("Binary/TimeKeeper.040", "Utilities/AmiTimeKeeper",
                     "TimeKeeper"),
                    ("Binary/TimeCtrl.040", "C", "TimeCtrl")),
            #  What its installer writes to ENVARC:AmiTimeKeeper. The
            #  interval is the one setting worth changing: the program's own
            #  17.5 seconds is the kind of polling the NTP pool asks clients
            #  not to do, and an hour is the longest it accepts.
            write=(Written("timekeeper.prefs",
                           "Prefs/Env-Archive/AmiTimeKeeper",
                           "SERVER=pool.ntp.org\n"
                           "INTERVAL=3600000\n"
                           "TIMEOUT=5000\n"
                           "CX_POPUP=NO\n"
                           "READONLY=NO\n"
                           "ACTIVE=YES\n"
                           #  Daylight saving too, which Locale's time
                           #  zone alone does not say.
                           "{tz_line}"),)),
        #  Run, because it is a commodity and never returns; ACTIVE, because
        #  it starts idle otherwise.
        startup=("IF EXISTS SYS:Utilities/AmiTimeKeeper/TimeKeeper",
                 "   Run >NIL: SYS:Utilities/AmiTimeKeeper/TimeKeeper "
                 "ACTIVE CX_POPUP=NO",
                 "EndIF"),
        note="Set to this computer's time zone, daylight saving included, "
             "by the TZ= line in ENVARC:AmiTimeKeeper/timekeeper.prefs, "
             "where this computer has one. "
             "Needs a TCP/IP stack.",
        evidence=("Utilities/AmiTimeKeeper/TimeKeeper",),
    ),
    Package(
        "smb2fs", "Network drives (smb2fs)",
        "Opens a shared folder on a Windows PC, a Mac or a NAS as an Amiga "
        "drive, over the SMB2 and SMB3 those machines still speak. Workbench, "
        "the Shell and every program then use it like a local disk.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  Not smbfs: even its 2024 release speaks only SMB1, which Windows
        #  and current Samba switch off.
        download=Download(
            "disk/misc/smb2fs.m68k-amigaos.lha",
            #  Its installer copies exactly one file: the build for the
            #  processor, to L:smb2-handler.
            rename=(("L/smb2-handler.020", "L", "smb2-handler"),),
            #  A template in Storage, where nothing mounts it at boot with
            #  the placeholder share still in it...
            write=(Written("SMB0", "Storage/DOSDrivers", SMB_DOSDRIVER),),
            #  ...and the icon that makes double clicking it mount it: the
            #  readme's own, pointed at C:Mount, which is how every DOSDriver
            #  icon works.
            retool=(("README.info", "Storage/DOSDrivers", "SMB0.info",
                     "C:Mount"),)),
        #  Its file system layer, and ReqTools for the password requester.
        requires=("filesysbox", "reqtools"),
        note="Edit the Startup line in Storage/DOSDrivers/SMB0 to name your "
             "server and share, then double click it. Needs a TCP/IP stack.",
        evidence=("L/smb2-handler",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/disk/misc/smb2fs.m68k-amigaos.readme'),
        ),
    ),
    Package(
        "bebboget", "bebboget",
        "Fetches a file from an https address on the Shell's command line, "
        "with its own TLS 1.3, so it needs no SSL library. A small, quick "
        "downloader for scripts.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  GPL 3 or later. One build per processor; its installer picks the
        #  040 build for a 68040, which is what Emu68 provides, and installs
        #  it as bebboget with the two helpers beside it in C:.
        download=Download(
            "comm/net/bebboget.lha",
            (("bebboget/installcerts", "C"),
             ("bebboget/bebborand", "C")),
            rename=(("bebboget/bebboget040", "C", "bebboget"),)),
        note="It ships no root certificates. To add them, run: bebboget "
             "--sloppy -o RAM:cacert.pem https://curl.se/ca/cacert.pem and "
             "then installcerts RAM:cacert.pem. Run bebborand now and then "
             "to refresh its random seed.",
        evidence=("C/bebboget",),
    ),
    Package(
        "nfshandler", "Network drives (NFS)",
        "Opens a folder exported by a Linux machine or a NAS over NFS "
        "version 3 as an Amiga drive. It carries a window to find servers "
        "and set up the drive, and an example mountlist.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  LGPL 2.1, one archive for every system; its installer takes the
        #  OS3 drawer on AmigaOS 3. It asks about NFSPrefs and the test
        #  tools separately and offers the mountlist in Storage, where
        #  nothing mounts it at boot with the placeholder server still in
        #  it; the same is done here. NFSPrefs is the one program that
        #  needs MUI. The documentation is not copied.
        download=Download(
            "comm/net/nfs-handler.lha",
            (("nfs-handler/OS3/L/nfs-handler", "L"),
             ("nfs-handler/OS3/C/NFSDismount", "C"),
             ("nfs-handler/OS3/Tools/nfsls", "C"),
             ("nfs-handler/OS3/Tools/NotifyTest", "C"),
             ("nfs-handler/OS3/Storage/DOSDrivers/NFS0",
              "Storage/DOSDrivers"),
             ("nfs-handler/OS3/Storage/DOSDrivers/NFS0.info",
              "Storage/DOSDrivers"),
             ("nfs-handler/NFSPrefs", "Prefs"),
             ("nfs-handler/NFSPrefs.info", "Prefs"))),
        requires=("mui",),
        needs_cpu=Cpu.M68020,
        note="Edit the Startup line in Storage/DOSDrivers/NFS0 to name your "
             "server and export, or use NFSPrefs, then double click NFS0. "
             "Needs a TCP/IP stack.",
        evidence=("L/nfs-handler",),
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/comm/net/nfs-handler.readme'),
        ),
    ),
    Package(
        "yam", "YAM (email)",
        "An email client: POP3 and SMTP over secure connections, with "
        "folders, filters, an address book and spam filtering. The one Amiga "
        "mail program that still speaks the TLS today's mail servers insist "
        "on.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  The 2.9 release of 2014 opens AmiSSL through the v4-and-older
        #  interface, which AmiSSL v5 does not carry, so it reaches no mail
        #  server that requires TLS 1.2 - which is all of them. The
        #  development build is maintained by AmiSSL's own maintainer and
        #  opens v5. It is published only as a rolling nightly release, so
        #  the newest build is looked up rather than named.
        download=Download(
            "https://api.github.com/repos/jens-maus/yam/releases/tags/"
            "nightly-builds",
            #  What its installer copies into the program's drawer. The
            #  classes and codesets.library in its Install drawer come from
            #  their own packages instead, which are as new or newer and
            #  which other programs share.
            (("YAM", "Internet/YAM"),
             (".addressbook", "Internet/YAM"),
             (".taglines", "Internet/YAM"),
             ("Catalogs", "Internet/YAM/Catalogs"),
             ("Resources", "Internet/YAM/Resources"),
             ("Rexx", "Internet/YAM/Rexx"),
             ("Docs", "Internet/YAM/Docs"),
             ("ReadMe", "Internet/YAM")),
            asset=r"YAM\d+dev-\d+-[0-9a-f]+-AmigaOS3\.lha",
            source="https://github.com/jens-maus/yam/releases"),
        requires=("mui", "mcc_nlist", "mcc_texteditor", "mcc_betterstring",
                  "mcc_thebar", "codesets", "amissl"),
        note="Installed into Internet/YAM, ready to run; no YAM: assign is "
             "needed. Secure mail goes through AmiSSL, installed with it.",
        evidence=("Internet/YAM/YAM",),
    ),
    Package(
        "amimail", "AmiMAIL (email)",
        "An IMAP and SMTP mail client with a ReAction window: up to five "
        "accounts, folders kept on the server, drafts, attachments, an "
        "address book and sign-in for Outlook.com and Hotmail. It leaves the "
        "mail on the server rather than keeping a copy on the card.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        #  The free build, published on Aminet as the whole of an installer
        #  distribution. The installer copies the program and its icon into
        #  a drawer picked by the user, the notification sounds into
        #  Prefs/Presets and the catalogues beside the program, which is where
        #  the program looks for them first; the same is done here.
        download=Download(
            "comm/mail/AmiMAIL.lha",
            (("AmiMAIL Free/Setup/AmiMAIL-Free", "Internet/AmiMAIL"),
             ("AmiMAIL Free/AmiMAIL_EN.guide", "Internet/AmiMAIL/Guides"),
             ("AmiMAIL Free/AmiMAIL_EN.guide.info",
              "Internet/AmiMAIL/Guides"),
             ("AmiMAIL Free/AmiMAIL_DE.guide", "Internet/AmiMAIL/Guides"),
             ("AmiMAIL Free/AmiMAIL_DE.guide.info",
              "Internet/AmiMAIL/Guides"),
             ("AmiMAIL Free/Setup/Locale/Catalogs/deutsch/AmiMAIL.catalog",
              "Internet/AmiMAIL/Catalogs/deutsch"),
             ("AmiMAIL Free/Setup/Notifications",
              "Prefs/Presets/Notifications")),
            #  The archive offers two icons and its installer asks which; the
            #  program is run by the name its icon has.
            rename=(("AmiMAIL Free/Setup/AmiMAIL_Mason.info",
                     "Internet/AmiMAIL", "AmiMAIL-Free.info"),),
            source="https://aminet.net/comm/mail/AmiMAIL.readme"),
        #  TLS goes through AmiSSL, which has to be 5.27 or newer: the
        #  AmiSSL 5 package is that release. The program asks for a 68020,
        #  the ReAction classes of version 44 and texteditor.gadget 15, which
        #  AmigaOS 3.2 and 3.9 carry and 3.1 and 3.5 do not.
        requires=("amissl",),
        needs_cpu=Cpu.M68020,
        note="Installed into Internet/AmiMAIL, ready to run as AmiMAIL-Free; "
             "accounts are set up in its own Account Settings. The licence "
             "allows use but not redistribution, so it is fetched from "
             "Aminet when the card is built and never bundled. The system "
             "date has to be right for the mail server's certificate to be "
             "accepted.",
        evidence=("Internet/AmiMAIL/AmiMAIL-Free",),
        os_advice=(
            OsAdvice(below='3.2', on=('3.5',),
                     why='It needs the ReAction classes of AmigaOS 3.2 or '
                         '3.9 and newer; 3.1 and 3.5 do not have them.',
                     source='https://aminet.net/comm/mail/AmiMAIL.readme'),
        ),
    ),

    Package(
        "asyncio", "asyncio.library",
        "Double-buffered file reading, so a player keeps its stream fed while "
        "the disk is busy with something else.",
        category=Category.SYSTEM,
        #  The archive is a developer kit; the library is the one file a card
        #  needs from it.
        download=Download("dev/c/AsyncIO.lha",
                          (("AsyncIO/libs/asyncio.library", "Libs"),)),
        support_only=True,
    ),
    Package(
        "mpegalib", "mpega.library",
        "Stephane Tavenard's MPEG audio decoder. AmigaAMP plays MP3 through it, "
        "and RiVA decodes the sound of a video with it.",
        category=Category.SYSTEM,
        #  Version 3 is one 68020 library in three flavours, none needing an
        #  FPU, so there is no build to pick per processor.  The -hifi one
        #  decodes at higher precision and follows the player's quality,
        #  mono, volume and loudness-tag settings; it costs about half as
        #  much CPU again as -bugfix, which a Pi has to spare.  The flavour
        #  that ignores the player's settings is left behind.  Programs open
        #  the library by the plain name.
        download=Download("util/libs/mpega_library_3.lha",
                          rename=(("mpega_library_3/mpega.library-hifi",
                                   "Libs", "mpega.library"),)),
        needs_cpu=Cpu.M68020,
        support_only=True,
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/libs/mpega_library_3.readme'),
        ),
    ),
    Package(
        "sndfile", "sndfile.library",
        "Reads WAV, AIFF and 8SVX for programs that would rather not, AmigaAMP "
        "among them.",
        category=Category.SYSTEM,
        #  Three 68k builds under three names.  AmigaAMP's own documentation
        #  asks for the one that does its own reading rather than going through
        #  asyncio.library, because it already does its buffering itself.
        download=Download("util/libs/sndfile.lha",
                          rename=(("sndfile/Libs/sndfile.library.noasync",
                                   "Libs", "sndfile.library"),)),
        support_only=True,
    ),
    Package(
        "amigaamp", "AmigaAMP",
        "An MP3 player and internet radio with a skinnable window, a spectrum "
        "analyser and playlists. MP3 and MP2 through mpega.library, WAV and "
        "AIFF through sndfile.library, Shoutcast streams through the TCP/IP "
        "stack.",
        category=Category.MEDIA,
        #  The 68k build of 3.35 - mus/play/AmigaAMP3.lha, the shorter name, is
        #  the PowerPC one.  Placed file by file: the archive's catalogs live in
        #  drawers named in their own languages ("espa\xf1ol", "t\xfcrk\xe7e"),
        #  which do not survive the trip onto an Amiga file system, and the
        #  program speaks English without them.  The alternative icon set is a
        #  matter of taste and stays behind.
        download=Download(
            "mus/play/AmigaAMP3-68k.lha",
            (("AmigaAMP3/AmigaAMP", "Audio/AmigaAMP3"),
             ("AmigaAMP3/AmigaAMP-Prefs", "Audio/AmigaAMP3"),
             ("AmigaAMP3/Plugins", "Audio/AmigaAMP3/Plugins"),
             ("AmigaAMP3/Skins", "Audio/AmigaAMP3/Skins"),
             ("AmigaAMP3/AmigaAMP.doc", "Audio/AmigaAMP3"),
             ("AmigaAMP3/FAQ.readme", "Audio/AmigaAMP3"),
             ("AmigaAMP3/AREXX.readme", "Audio/AmigaAMP3"),
             #  The drawer's own icon, which lives beside the drawer.
             ("AmigaAMP3.info", "Audio"))),
        #  asyncio is the one its documentation calls an absolute minimum; it
        #  plays nothing in MP3 without mpega and nothing in WAV without
        #  sndfile, and it talks to the sound hardware only through AHI.
        requires=("ahi", "asyncio", "mpegalib", "sndfile", "classact"),
        needs_cpu=Cpu.M68040,
        note="Installed into Audio/AmigaAMP3. Its plain window and its "
             "preferences are drawn with ReAction, which ClassAct supplies on "
             "Workbench 3.1. AHI comes already set to the stereo++ mode it "
             "asks for.",
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/mus/play/AmigaAMP3-68k.readme'),
        ),
    ),
    Package(
        "lumiamp", "LumiAMP",
        "A music player with internet radio and a station search: MP3 "
        "through mpega.library, and AAC, FLAC, Ogg and tracker modules when "
        "their optional libraries are installed. Output goes through AHI or "
        "straight to Paula.",
        category=Category.MEDIA,
        #  It runs from the drawer it sits in and finds its catalogs, guides
        #  and visualisation plugins there, so the drawer is placed as it
        #  ships.  The Installer script and its icon only copy the same files
        #  somewhere else and check for the libraries, which are packages
        #  here.
        download=Download(
            "mus/play/LumiAMP.lha",
            (("LumiAMP/LumiAMP", "Audio/LumiAMP"),
             ("LumiAMP/LumiAMP.info", "Audio/LumiAMP"),
             ("LumiAMP/Catalogs", "Audio/LumiAMP/Catalogs"),
             ("LumiAMP/Help", "Audio/LumiAMP/Help"),
             ("LumiAMP/Plugins", "Audio/LumiAMP/Plugins"),
             ("LumiAMP/Readme", "Audio/LumiAMP"),
             ("LumiAMP/Readme.info", "Audio/LumiAMP"),
             ("LumiAMP.info", "Audio"))),
        #  Its readme: MUI 3.8, NList.mcc ("without it LumiAMP will not start"),
        #  mpega.library for MP3 and codesets.library for tag text.
        requires=("mui", "mcc_nlist", "mpegalib", "codesets"),
        needs_cpu=Cpu.M68020,
        note="Installed into Audio/LumiAMP. Internet radio, the station "
             "search and the update check need a TCP/IP stack, and https "
             "streams need AmiSSL as well; playing files needs neither. "
             "The AAC, FLAC, Ogg Vorbis and Opus decoders are separate "
             "libraries and are not installed.",
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/mus/play/LumiAMP.readme'),
        ),
    ),
    Package(
        "riva", "RiVA",
        "The fastest MPEG-1 video player for a 68k Amiga, on an AGA screen "
        "with its own HAM8 dithering or on the Pi's HDMI through Picasso96.",
        category=Category.MEDIA,
        #  Two builds ship side by side and only one is for this machine: the
        #  "apollo" one is written for the Vampire's AMMX instructions and stops
        #  on any other 68k.  Placed by name for that reason - neither suffix is
        #  a processor the leftover sweep recognises - and renamed so the drawer
        #  holds "RiVA" rather than a version number.
        download=Download(
            "gfx/show/RiVA-0.54.lha",
            (("RiVA-0.54/RiVA.guide", "Programs/RiVA"),),
            rename=(("RiVA-0.54/RiVA-0.54-m68k", "Programs/RiVA", "RiVA"),
                    ("RiVA-0.54/RiVA-0.54-m68k.info", "Programs/RiVA",
                     "RiVA.info"),
                    ("RiVA-0.54.info", "Programs", "RiVA.info"))),
        #  Its sound is decoded by mpega.library; without it a film plays
        #  silent.  It drives Paula directly by default, so AHI is optional.
        requires=("mpegalib",),
        chipsets=(Chipset.AGA,),
        or_rtg=True,
        #  Its own readme for 0.54: "classic m68k compatible build (68040+)".
        needs_cpu=Cpu.M68040,
        note="Installed into Programs/RiVA. It plays MPEG-1 only; anything "
             "newer has to be converted first, and its guide gives the ffmpeg "
             "settings. Start it with DISPLAY=HICOLOR on an RTG screen.",
    ),
    Package(
        "mintvid", "MintVID",
        "A video player for accelerated 68k Amigas and the PiStorm: "
        "Cinepak, MPEG-1 and 2, MPEG-4, WMV, DV and H.264 from files, HTTP "
        "and HLS streams, IPTV lists and YouTube, on a native screen or "
        "through RTG. On a PiStorm it can decode H.264 on the Pi's "
        "VideoCore.",
        category=Category.MEDIA,
        #  One archive with a build per processor, each in a drawer of its
        #  own holding the player, both GUIs, the decoder and the YouTube and
        #  IPTV browsers.  The drawer for the card's processor is placed as
        #  Programs/MintVID, so a card never carries three copies.  The
        #  68040 drawer is the one its readme names for Emu68, and the only
        #  one with mrberry, the VideoCore player.  The 68020 drawer is
        #  untested by its author and left behind; the player asks for a
        #  68030.  berryvp.library is mrberry's helper and sits in LIBS:.
        download=Download(
            "gfx/show/MintVID.lha",
            (("MintVID.readme", "Programs/MintVID"),
             ("CHANGELOG.txt", "Programs/MintVID"),
             #  MIT for MintVID and for the PiStorm player, GPL-2.0 for the
             #  libmpeg2 and AC-3 code linked into the decoder: the licence
             #  notices travel with the binaries.
             ("LICENSES", "Programs/MintVID/LICENSES"),
             ("PiStorm/ReadMe-PiStorm", "Programs/MintVID"),
             ("PiStorm/Libs/berryvp.library", "Libs")),
            cpu_items=tuple(
                (cpu.value, f"MintVID{build}", "Programs/MintVID")
                for cpu, build in ((Cpu.M68030, "030"), (Cpu.M68040, "040"),
                                   (Cpu.M68060, "060"))),
            #  The drawer's icon sits beside the drawer, under the name the
            #  drawer has on the card.
            cpu_rename=tuple(
                (cpu.value, f"MintVID{build}.info", "Programs", "MintVID.info")
                for cpu, build in ((Cpu.M68030, "030"), (Cpu.M68040, "040"),
                                   (Cpu.M68060, "060")))),
        #  Online features, YouTube and IPTV over HTTPS, go through AmiSSL 5.
        requires=("amissl",),
        needs_cpu=Cpu.M68030,
        #  Its readme: the Pi's video decoder cannot start without gpu_mem=64
        #  or more in config.txt.
        config_minimums=(("gpu_mem", 64),),
        note="Installed into Programs/MintVID. Streams and YouTube need a "
             "TCP/IP stack as well as AmiSSL. For H.264 on the Pi's "
             "VideoCore, start the 040 build and pick PiStorm (VideoCore); "
             "gpu_mem is raised to 64 MB in config.txt for it, and its "
             "author asks for 128 MB or more on a CM4.",
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/gfx/show/MintVID.readme'),
        ),
    ),
    Package(
        "frogger", "Frogger NG",
        "A video player for nearly everything a 68k can keep up with: MPEG-1 "
        "and 2, VideoCD, AVI with DivX or Cinepak, QuickTime, RealVideo and "
        "Windows Media, through 31 codecs.",
        category=Category.MEDIA,
        #  Placed whole: it looks for its two libraries and its codecs_68k
        #  drawer beside itself, and its guide says plainly there is no
        #  installer, just copy it.  The archive carries the 68k keyfile its
        #  author released for free in 2011 (the same file as Aminet's
        #  FroggerKeys); without it every film stops at 30%.
        download=Download("gfx/show/FroggerNG_207.lha",
                          (("FroggerNG", "Programs/FroggerNG"),)),
        #  ReqTools for its file requester - a hard failure without it - and
        #  AHI for every sound it makes.
        requires=("ahi", "reqtools"),
        chipsets=(Chipset.AGA,),
        or_rtg=True,
        #  It uses the FPU freely, which Emu68 provides.
        needs_cpu=Cpu.M68020,
        note="Installed into Programs/FroggerNG, registered. It wants a big "
             "stack, which its icon already gives it; started from a Shell, "
             "set Stack 100000 first.",
    ),
    Package(
        "ags2_screens", "AGS2 pictures",
        "The background pictures and icon ArcadeGameSelector 2 is drawn "
        "with.",
        category=Category.SYSTEM,
        #  Per Olofsson's own 2020 release, an LhA inside a zip. Only the
        #  layout's pictures, the readme and an icon are taken: its programs
        #  are older than the 2022 build, and its AGA.ags and OCS.ags drawers
        #  are a sample menu - scripts that only print "this is the sample
        #  script", beside screenshots of commercial games that are not the
        #  author's to give away.
        download=Download(
            "https://github.com/MagerValp/ArcadeGameSelector/releases/"
            "download/v2020.04.14/AGS2-20200414.lha.zip",
            (("AGS2/WB13-Background.iff", AGS2),
             ("AGS2/WB13-Empty.iff", AGS2),
             ("AGS2/README.txt", AGS2)),
            inner=("AGS2-20200414.lha",),
            #  The release's own test-script icon, pointed at IconX, so the
            #  start script opens by double click; an invented icon would
            #  have no picture.
            retool=(("AGS2/Test AGS2 OCS.info", AGS2,
                     "Game Selector.info", "C:IconX"),),
            source="https://github.com/MagerValp/ArcadeGameSelector/releases"),
        support_only=True,
        evidence=(AGS2 + "/WB13-Background.iff",),
    ),
    Package(
        "ags2", "AGS2 game selector",
        "A full-screen games menu worked with the joystick - the menu program "
        "of the Amiga Game Selector distribution. Its menu is built from the "
        "games on your drives, in the drawers they are already sorted into.",
        category=Category.GAMES,
        #  Not Paul Vince's "Amiga Game Selector" itself: that is a whole
        #  Workbench distribution of many gigabytes, bundling thousands of
        #  games - commercial ones among them - and not this tool's to hand
        #  out. Its menu program is this, which its authors publish on
        #  GitHub with its source; David Lindecrantz's 2022 build is the
        #  newest, and the only one that follows menus more than two deep.
        #  No repository carries a licence, so it is fetched from its
        #  publisher at build time and never kept anywhere else.
        download=Download(
            "https://github.com/Optiroc/ArcadeGameSelector/releases/"
            "download/v2022.08.26/AGS2-20220826.lha",
            (("AGS2/AGS2", AGS2),
             ("AGS2/AGS2menu", AGS2),
             ("AGS2/AGS2helper", AGS2)),
            #  It finds its menu, its settings and its pictures through AGS:,
            #  so the script its icon runs makes the assign, and takes it
            #  away again on the way back to Workbench.
            write=(Written("Game Selector", AGS2,
                           "; Game Selector - written by the PiStorm imager.\n"
                           f"Assign >NIL: AGS: SYS:{AGS2}\n"
                           f"SYS:{AGS2}/AGS2\n"
                           "Assign >NIL: AGS: REMOVE\n"),),
            source="https://github.com/Optiroc/ArcadeGameSelector/releases"),
        #  It opens a native screen sized from its background picture; an
        #  RTG mode can only be named by the Picasso96 mode ID of the card
        #  being built, which nothing here works out yet.
        native_only=True,
        #  Every entry the build writes is a WHDLoad command line.
        requires=("ags2_screens", "whdload"),
        content_words=("game",),
        wants_content=True,
        content_menu=AGS2,
        media="each game's screenshot and description in the menu, a few "
              "hundred kilobytes a game",
        note=f"Double click {AGS2}/Game Selector; Esc or the CD32 blue "
             "button returns to Workbench. Each game's icon settings were "
             "copied into its menu entry when the card was built, so games "
             "added later appear when the card is rebuilt.",
        evidence=(AGS2 + "/AGS2menu",),
    ),
    Package(
        "scummvm", "ScummVM",
        "The interpreter that plays the classic point-and-click adventures - "
        "Monkey Island, Day of the Tentacle, Beneath a Steel Sky, Simon the "
        "Sorcerer and many more - from their original data files, on the Pi's "
        "HDMI. Brings no games; the freeware ones are ticks of their own.",
        category=Category.GAMES,
        #  NovaCoder's 2.5.1 port, the only RTG ScummVM 2.x for 68k.  Placed by
        #  name to leave out 18 MB of documentation and the source zip; extras
        #  stays whole because which engine data a game needs is decided by the
        #  game, not by this catalogue.  Its ini already points every path at
        #  PROGDIR:, so the drawer can live anywhere.
        download=Download(
            "game/misc/ScummVM_RTG_060.lha",
            (("ScummVM/ScummVM", "Games/ScummVM"),
             ("ScummVM/translations.dat", "Games/ScummVM"),
             ("ScummVM/extras", "Games/ScummVM/extras"),
             ("ScummVM/scummmodern", "Games/ScummVM/scummmodern"),
             ("ScummVM/scummclassic", "Games/ScummVM/scummclassic"),
             ("ScummVM/scummremastered", "Games/ScummVM/scummremastered"),
             ("ScummVM/games", "Games/ScummVM/games"),
             ("ScummVM/saves", "Games/ScummVM/saves"),
             ("ScummVM/ScummVM.readme", "Games/ScummVM"),
             ("ScummVM/README.md", "Games/ScummVM"),
             ("ScummVM/COPYING", "Games/ScummVM"),
             ("ScummVM.info", "Games")),
            #  Its own settings, with a section for each freeware game
            #  ticked beside it, so they are in the launcher from the start.
            made=(Made("ScummVM/scummvm.ini", "scummvm.ini", "Games/ScummVM",
                       lambda source, chosen: scummvm_ini(
                           source, chosen, "Games/ScummVM")),)),
        requires=("ahi", "picasso96"),
        rtg_only=True,
        #  Built for the 68060 and its readme names the PiStorm as the machine
        #  it is for.  Emu68 presents itself as a 68040 but executes the whole
        #  020-060 instruction set and has an FPU, which this build uses
        #  throughout; recording 68060 would refuse it on the hardware it was
        #  made for.
        needs_cpu=Cpu.M68040,
        note="Installed into Games/ScummVM, about 60 MB. Its author asks for "
             "a 32-bit screen mode and a PiStorm with a Raspberry Pi 4; on a "
             "Pi 3 it runs, slowly. The freeware games ticked with it are "
             "already in its launcher; add others with Add Game or Mass Add, "
             "pointed at Games/ScummVM/games.",
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/game/misc/ScummVM_RTG_060.readme'),
        ),
    ),
    Package(
        "scummvm_lure", "Lure of the Temptress (freeware)",
        "Revolution's first adventure, released free by its makers. 5 MB.",
        category=Category.GAMES,
        download=Download(
            "https://downloads.scummvm.org/frs/extras/"
            "Lure%20of%20the%20Temptress/lure-1.1.zip",
            (("lure", "Games/ScummVM/games/Lure"),),
            source="scummvm.org"),
        requires=("scummvm",),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        scummvm=ScummGame("lure", "lure",
                          "Lure of the Temptress (DOS/English)"),
    ),
    Package(
        "scummvm_bass", "Beneath a Steel Sky (freeware)",
        "Revolution's cyberpunk adventure, released free by its makers - the "
        "floppy version, 9 MB on the card. The CD version adds speech and is "
        "66 MB to fetch.",
        category=Category.GAMES,
        download=Download(
            "https://downloads.scummvm.org/frs/extras/"
            "Beneath%20a%20Steel%20Sky/BASS-Floppy-1.3.zip",
            (("sky.dsk", "Games/ScummVM/games/BASS"),
             ("sky.dnr", "Games/ScummVM/games/BASS"),
             ("readme.txt", "Games/ScummVM/games/BASS")),
            source="scummvm.org"),
        requires=("scummvm",),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        scummvm=ScummGame("sky", "sky",
                          "Beneath a Steel Sky (Floppy/DOS/English)"),
    ),
    Package(
        "scummvm_fotaq", "Flight of the Amazon Queen (freeware)",
        "The 1995 adventure, released free by its authors - the floppy version, "
        "23 MB on the card and uncompressed, which is what a 68k wants.",
        category=Category.GAMES,
        download=Download(
            "https://downloads.scummvm.org/frs/extras/"
            "Flight%20of%20the%20Amazon%20Queen/FOTAQ_Floppy.zip",
            (("FOTAQ_Floppy", "Games/ScummVM/games/FOTAQ"),),
            source="scummvm.org"),
        requires=("scummvm",),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        scummvm=ScummGame("queen", "queen",
                          "Flight of the Amazon Queen (Floppy/DOS/English)"),
    ),
    Package(
        "scummvm_drascula", "Drascula: The Vampire Strikes Back (freeware)",
        "Alcachofa Soft's comedy adventure, released free. 33 MB, without its "
        "music (another 36 MB, not fetched).",
        category=Category.GAMES,
        download=Download(
            "https://downloads.scummvm.org/frs/extras/"
            "Drascula_%20The%20Vampire%20Strikes%20Back/drascula-1.0.zip",
            (("Packet.001", "Games/ScummVM/games/Drascula"),
             ("readme.txt", "Games/ScummVM/games/Drascula"),
             ("drascula.doc", "Games/ScummVM/games/Drascula")),
            source="scummvm.org"),
        requires=("scummvm",),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        scummvm=ScummGame("drascula", "drascula",
                          "Drascula: The Vampire Strikes Back (DOS/English)"),
    ),
    Package(
        "adoom", "ADoom",
        "DOOM for the Amiga, built from id's released source: on AGA through "
        "its own chunky-to-planar, or on the Pi's HDMI with -rtg. Brings the "
        "engine only; the shareware episode is a tick of its own.",
        category=Category.GAMES,
        #  1.4, the last complete release; 1.4.1 on Aminet is a bare faster
        #  executable for graphics cards, not a package.  It looks for the WAD
        #  in the drawer it is started from.
        download=Download(
            "game/shoot/ADoom-1.4.lha",
            (("adoom/ADoom", "Games/ADoom"),
             ("adoom/ADoom.readme", "Games/ADoom"),
             ("adoom/amiga_notes.txt", "Games/ADoom"),
             ("adoom/UserHints.txt", "Games/ADoom"),
             #  Music: opened by name, so it goes where the system looks.
             ("adoom/doomsound.library", "Libs"),
             ("ADoom.info", "Games"))),
        chipsets=(Chipset.AGA,),
        or_rtg=True,
        needs_cpu=Cpu.M68020,
        note="Installed into Games/ADoom. It asks for a screen mode the first "
             "time and remembers it in its icon; on the Pi's HDMI add -rtg "
             "-directcgx to the icon's tool types. Music needs the instrument "
             "set from Aminet game/shoot/ADoom_Instr.lha, which is not "
             "installed.",
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/game/shoot/ADoom-1.4.readme'),
        ),
    ),
    Package(
        "doom_shareware", "DOOM shareware episode",
        "Knee-Deep in the Dead: the nine levels id Software gave away as "
        "shareware, version 1.9, fetched from id's archive and put beside "
        "ADoom.",
        category=Category.GAMES,
        #  The idgames mirror of id's own idstuff directory.  The WAD is inside
        #  a DOS self-extractor split over two files, so the two halves are
        #  joined and unpacked as one archive.
        download=Download(
            "https://www.gamers.org/pub/idgames/idstuff/doom/doom19s.zip",
            (("DOOM1.WAD", "Games/ADoom"),
             ("README.TXT", "Games/ADoom")),
            inner=("DOOMS_19.1", "DOOMS_19.2"),
            source="the idgames archive (id Software's idstuff)"),
        requires=("adoom",),
        chipsets=(Chipset.AGA,),
        or_rtg=True,
        needs_cpu=Cpu.M68020,
    ),
    Package(
        "amiquake", "AmiQuake",
        "Quake on the Pi's HDMI: NovaCoder's port of WinQuake with FitzQuake's "
        "and qbism's improvements, coloured lighting included. Brings the "
        "engine only; the shareware episode is a tick of its own.",
        category=Category.GAMES,
        #  The RTG build.  Its readme names the PiStorm with a Pi 4 as the
        #  machine it is for, wants a 32-bit screen mode, and uses the FPU on
        #  every frame.  The source zip and a sample screenshot stay behind.
        download=Download(
            "game/shoot/AmiQuake_RTG.lha",
            (("AmiQuake/AmiQuake", "Games/AmiQuake"),
             ("AmiQuake/ID1", "Games/AmiQuake/ID1"),
             ("AmiQuake/video_config.cfg", "Games/AmiQuake"),
             ("AmiQuake/q_console.txt", "Games/AmiQuake"),
             ("AmiQuake/AmiQuake.readme", "Games/AmiQuake"),
             ("AmiQuake/README.TXT", "Games/AmiQuake"),
             ("AmiQuake/WQREADME.TXT", "Games/AmiQuake"),
             ("AmiQuake/GNU.TXT", "Games/AmiQuake"),
             ("AmiQuake.info", "Games"))),
        requires=("ahi", "picasso96"),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        note="Installed into Games/AmiQuake, about 22 MB. Its author asks for "
             "a 32-bit screen mode and a Raspberry Pi 4. Music needs the "
             "digital music packs, which are not installed.",
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/game/shoot/AmiQuake_RTG.readme'),
        ),
    ),
    Package(
        "amiquake2", "AmiQuake II",
        "Quake II on the Pi's HDMI: NovaCoder's port of Yamagi Quake II with "
        "qbism's renderer. Brings the engine only; the game's own data "
        "files are the player's to supply.",
        category=Category.GAMES,
        #  The RTG build, 3.09.  Its readme asks for an RTG screen in a
        #  32-bit mode, a PiStorm with a Pi 4 or better and AHI.  The
        #  source zip, the HTML manual of 121 files, a sample screenshot and the
        #  empty save slots stay behind; the engine's licence and readme are
        #  kept.  baseq2 is made with its settings file so that pak0.pak has
        #  a drawer to go into.
        download=Download(
            "game/shoot/AmiQuake2_RTG.lha",
            (("AmiQuake2/AmiQuake2", "Games/AmiQuake2"),
             ("AmiQuake2/AmiQuake2.info", "Games/AmiQuake2"),
             ("AmiQuake2/AmiQuake2.readme", "Games/AmiQuake2"),
             ("AmiQuake2/q_console.txt", "Games/AmiQuake2"),
             ("AmiQuake2/baseq2/config.cfg", "Games/AmiQuake2/baseq2"),
             ("AmiQuake2/baseq2.info", "Games/AmiQuake2"),
             ("AmiQuake2/baseq2/music/place_music_files_here.txt",
              "Games/AmiQuake2/baseq2/music"),
             ("AmiQuake2/docs/README.txt", "Games/AmiQuake2/docs"),
             ("AmiQuake2/docs/LICENSE.txt", "Games/AmiQuake2/docs"),
             ("AmiQuake2.info", "Games"))),
        requires=("ahi", "picasso96"),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        note="Installed into Games/AmiQuake2. The game's data is not "
             "included: copy pak0.pak, and the other .pak files, from your "
             "own copy of Quake II or its demo into "
             "Games/AmiQuake2/baseq2. Its author asks for a 32-bit screen "
             "mode, a Raspberry Pi 4 or better and AHI 4.18, since later "
             "versions are too slow. Music needs the digital music packs, "
             "which are not installed.",
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/game/shoot/AmiQuake2_RTG.readme'),
        ),
    ),
    Package(
        "quake_shareware", "Quake shareware episode",
        "Dimension of the Doomed: the first episode of Quake as id Software "
        "released it free, version 1.06, fetched from id's archive with its "
        "licence beside it.",
        category=Category.GAMES,
        #  pak0.pak is inside resource.1, an LhA archive with a DOS stub, inside
        #  the zip.  id's licence has to travel with the data, so it is placed
        #  beside it.
        download=Download(
            "https://www.gamers.org/pub/idgames/idstuff/quake/quake106.zip",
            (("ID1/PAK0.PAK", "Games/AmiQuake/ID1"),
             ("SLICNSE.TXT", "Games/AmiQuake"),
             ("LICINFO.TXT", "Games/AmiQuake")),
            inner=("resource.1",),
            source="the idgames archive (id Software's idstuff)"),
        requires=("amiquake",),
        rtg_only=True,
        needs_cpu=Cpu.M68040,
        note="id's shareware licence allows it to be installed and played for "
             "free; it does not allow a card carrying it to be sold.",
    ),
    Package(
        "videocore15", "VideoCore.card 1.5",
        "Emu68's RTG driver, version 1.5, as published with the Emu68 1.1 "
        "beta. Emu68 1.1 refuses the older driver.",
        category=Category.SYSTEM,
        #  An asset of a GitHub pre-release, looked up by tag rather than
        #  named by address.  It is the card Emu68 1.1 asks for, "version
        #  1.5", and is placed where Picasso96 looks for its board drivers.
        download=Download(
            "https://api.github.com/repos/michalsc/Emu68/releases/tags/"
            "v1.1.0-beta.1",
            (("VideoCore.card", "Libs/Picasso96"),),
            asset=r"VideoCore\.card", plain=True,
            source="https://github.com/michalsc/Emu68/releases"),
        requires=("picasso96",),
        after=("picasso96",),
        rtg_only=True,
        min_emu68=(1, 1, 0),
        supplies_rtg_card=True,
        emu68_only=True,
        note="Off unless chosen: the build otherwise adds the driver that "
             "matches the Emu68 release it installs. Choosing this one puts "
             "this version in its place.",
    ),
    Package(
        "dopus5", "Directory Opus 5 (Magellan)",
        "The two-pane file manager, released as open source by GPSoftware and "
        "continued since: listers, buttons, filetypes, FTP and archive "
        "browsing. It can replace the Workbench desktop, though it is not "
        "set to.",
        category=Category.FILES,
        #  5.107, AROS Public License 1.1, for a 68020 or newer. Opus 4 is
        #  the separate "dopus4ng" package: Aminet's 4.18.22 is the AmigaOS 4
        #  port, but the 4.2x line continues the 68k original. Its installer
        #  copies the DOpus5 drawer, and with the default answers writes an
        #  assign and a command path into User-Startup. Opus 5 assigns
        #  DOPUS5: to itself when it starts, but ARexx scripts and the
        #  commands in DOpus5:C need the assign without it. The installer's
        #  other choices - Workbench replacement, the MagicWB images and the
        #  translations - are left to a person to run it for.
        download=Download("util/dopus/DOpus5_os3.lha",
                          (("DOpus5", "Programs/DOpus5"),
                           ("DOpus5.info", "Programs"))),
        needs_cpu=Cpu.M68020,
        startup=("Assign DOpus5: SYS:Programs/DOpus5",
                 "Path DOpus5:C ADD"),
        note="Installed into Programs/DOpus5. It is not started at boot; drag "
             "DirectoryOpus into WBStartup to have it run every time.",
        evidence=("Programs/DOpus5/DirectoryOpus",),
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/util/dopus/DOpus5_os3.readme'),
        ),
    ),
    Package(
        "dopus4ng", "Directory Opus 4",
        "The classic two-pane Directory Opus 4, continued for AmigaOS 3: "
        "listers, buttons, filetypes, a viewer, and Compare, Diff and CRC "
        "commands. It is lighter than Opus 5, and the two keep separate "
        "configurations.",
        category=Category.FILES,
        #  GPL, continued by the community from the released source. The
        #  program opens its dopus.library from its own Libs drawer before
        #  LIBS:, so the drawer goes whole and nothing joins the system
        #  drawers; only the command line tools its readme names go to C:.
        #  Combine is not C:Join, which stays as it is.
        download=Download("util/dopus/DOpus4NG.lha",
                          (("DOpus4NG", "Programs/DOpus4NG"),
                           ("DOpus4NG/C/DOpusRT", "C"),
                           ("DOpus4NG/C/Split", "C"),
                           ("DOpus4NG/C/Combine", "C"),
                           ("DOpus4NG/C/Checksum", "C"))),
        needs_cpu=Cpu.M68020,
        note="Version 4.22, installed into Programs/DOpus4NG. It is not "
             "started at boot, and it does not take Opus 5's place: both can "
             "be on a card. Keep a copy of any DirectoryOpus.CFG you bring.",
        evidence=("Programs/DOpus4NG/DirectoryOpus",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/dopus/DOpus4NG.readme'),
        ),
    ),
    Package(
        "parma", "parma",
        "Shows an IDE drive's identity, geometry and power state, and sets its "
        "power management, read look-ahead and transfer mode, through the "
        "driver's ATA pass-through. For a card that carries an IDE drive.",
        category=Category.EXTRAS,
        #  GPL 2 only, 23 KB. One command line program, so it goes into C:.
        download=Download("disk/misc/parma.lha", (("parma/parma", "C"),)),
        note="Version 1.0, run from a Shell as parma -u <unit> -I. It needs a "
             "device driver that supports ATA pass-through, such as "
             "lide.device 40.12 or newer; it does nothing for the SD card.",
        evidence=("C/parma",),
    ),
    Package(
        "scout", "Scout",
        "The system monitor: every task, library, device, port, interrupt, "
        "assign and expansion board, and the power to freeze, signal or remove "
        "most of them. The tool to reach for when something has hung.",
        category=Category.EXTRAS,
        #  The archive carries its own identify.library and NList classes from
        #  2006; the catalogue's packages for both are newer, so those are what
        #  it gets.  The binary is named for its OS; the icon launches "Scout".
        download=Download(
            "util/moni/Scout_os3.lha",
            (("Scout/arexx", "Utilities/Scout/arexx"),
             ("Scout/help/english", "Utilities/Scout/help/english"),
             ("Scout/Scout.readme", "Utilities/Scout"),
             ("Scout/Scout.history", "Utilities/Scout"),
             ("Scout.info", "Utilities")),
            rename=(("Scout/Scout.os3", "Utilities/Scout", "Scout"),
                    ("Scout/Scout.os3.info", "Utilities/Scout", "Scout.info"))),
        #  identify.library is a hard requirement - it will not start without
        #  it.  MUI is only for the window: from a Shell it works without.
        requires=("mui", "mcc_nlist", "mcc_urltext", "identify"),
        note="Installed into Utilities/Scout, ready to run.",
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/moni/Scout_os3.readme'),
        ),
    ),

    Package(
        "xad_key", "XAD keyfile",
        "The free registration keyfile for xadmaster.library, which stops its "
        "shareware reminder appearing.",
        category=Category.SYSTEM,
        #  Released to Aminet with Dirk Stoecker's permission. The library
        #  looks in $KEYPATH, then KEYS:, then S: - a card has neither of the
        #  first two, so S: is where it goes.
        download=Download("util/arc/xadmaster-key.lha",
                          (("xadmaster.key", "S"),)),
        support_only=True,
    ),
    Package(
        "xad", "XAD unarchiver",
        "Opens nearly every archive format the Amiga has met - Zip, LZX, DMS, "
        "Tar, GZip, BZip2, RAR and CAB among them - through one library, with "
        "xadUnFile and xadUnDisk to use it from the Shell. Without it a card "
        "can unpack .lha and nothing else.",
        category=Category.FILES,
        download=Download(
            #  Filled in from ``per_cpu``: Dirk Stoecker builds one archive per
            #  processor family rather than one holding several builds, and his
            #  readme names the 020 one as the build for a 68020, 68030 or
            #  68040 - there is no 040 archive, so three entries share it.
            "",
            (("xad/Libs/xadmaster.library", "Libs"),
             #  The library reads Zip, DMS, LhA, Tar and GZip itself; LZX, RAR,
             #  BZip2, CAB and the disk image formats are clients in LIBS:xad.
             #  Without this drawer xadUnFile calls an .lzx an unknown format.
             ("xad/Libs/xad", "Libs/xad"),
             ("xad/C/xadUnFile", "C"),
             ("xad/C/xadUnFileM", "C"),
             ("xad/C/xadUnDisk", "C"),
             ("xad/C/xadUnTar", "C"),
             ("xad/C/xadList", "C"),
             ("xad/C/xadLibInfo", "C"),
             ("xad/C/xad2lha", "C"),
             ("xad/C/exe2arc", "C")),
            #  xadUnF is left out on purpose: it is a Shell script, and a
            #  script in C: only runs by name with its "s" protection bit set,
            #  which LhA records and 7-Zip throws away on the way through.
            per_cpu=(
                (Cpu.M68000.value, "util/arc/xadmaster000.lha"),
                (Cpu.M68020.value, "util/arc/xadmaster020.lha"),
                (Cpu.M68030.value, "util/arc/xadmaster020.lha"),
                (Cpu.M68040.value, "util/arc/xadmaster020.lha"),
                (Cpu.M68060.value, "util/arc/xadmaster060.lha"),
            )),
        #  The library is shareware with no restrictions except a reminder
        #  that pops up "sometimes"; the keyfile silences it.
        requires=("xad_key",),
        default=True,
        note="Version 12.1, the last 68k release. Shell use: xadUnFile "
             "<archive> <drawer>, or xadUnDisk <file>.dms <file>.adf.",
        evidence=("Libs/xadmaster.library",),
    ),
    Package(
        "xad_7z", "7-Zip archives for XAD",
        "Teaches XAD - and so xadUnFile and anything built on it - to open "
        ".7z archives.",
        category=Category.FILES,
        download=Download("util/arc/xad_7z.lha",
                          (("xad_7z/OS3/7z", "Libs/xad"),)),
        requires=("xad",),
        #  Its own history says of the 68k build: "Reduce stack usage (still
        #  too high for 68k, exercise caution)".
        note="Version 2.8. Large .7z archives want a big stack: run "
             "'Stack 65536' in the Shell before xadUnFile.",
    ),
    Package(
        "xad_rar", "RAR3 archives for XAD",
        "Replaces XAD's RAR client with one that reads RAR 3 archives, the "
        "kind made since 2002.",
        category=Category.FILES,
        #  The same file name as the client XAD ships, at version 2.5 against
        #  1.7 - so the newer one wins without being told to.
        download=Download("util/arc/xad_rar.lha",
                          (("xad_rar/OS3/RAR", "Libs/xad"),)),
        requires=("xad",),
        note="Version 2.5. It cannot open Windows self-extracting RARs, which "
             "XAD's own older client could.",
    ),
    Package(
        "xfd", "XFD decruncher",
        "Unpacks files squeezed by the Amiga's many executable and data "
        "crunchers - PowerPacker, Imploder, ByteKiller and dozens more.",
        category=Category.FILES,
        download=Download("util/pack/xfdmaster.lha",
                          (("xfd_User/Libs/xfdmaster.library", "Libs"),
                           ("xfd_User/Libs/xfd", "Libs/xfd"),
                           ("xfd_User/C", "C"))),
        note="xfdmaster.library 39.15. Shell use: xfdDecrunch <file>.",
    ),
    Package(
        "lzx", "LZX",
        "The archiver much of the Amiga's later software - and many game and "
        "demo collections - was packed with. Makes .lzx archives as well as "
        "unpacking them.",
        category=Category.FILES,
        download=Download("util/arc/lzx121r1.lha",
                          #  The registered build will not run without its
                          #  keyfile in L:, and the generic one its author
                          #  released as freeware is in the same archive.
                          (("LZX.Keyfile", "L"),),
                          rename=(("LZX_68040r", "C", "LZX"),)),
        note="LZX 1.21R, the 68040 build, installed as C:LZX with the "
             "freeware keyfile in L:. XAD unpacks .lzx too; this is the one "
             "that can make them.",
    ),
    Package(
        "unzip", "UnZip",
        "Info-ZIP's UnZip, rebuilt in 2026 with every published security fix. "
        "Opens the .zip files today's computers make - ZIP64 and UTF-8 names "
        "included - which the older Amiga unzippers, XAD among them, refuse.",
        category=Category.FILES,
        #  The 020 builds: the readme calls them "about 5% smaller and faster
        #  but need a 68020 or better", which Emu68 is. UnZipSFX and MakeSFX
        #  are for making self-extracting archives and are left out.
        download=Download("util/arc/UnZip-6.0.lha",
                          (("UnZip/020/UnZip", "C"),
                           ("UnZip/020/FUnZip", "C")),
                          #  Its readme: without TZ it "says so and treats
                          #  archive times as local time". An environment
                          #  variable is the file's contents, with no line
                          #  ending to become part of the value.
                          write=(Written("TZ", "Prefs/Env-Archive", "{tz}"),)),
        default=True,
        note="UnZip 6.0-31. Shell use: UnZip <file>.zip -d <drawer>. "
             "ENVARC:TZ is set to this computer's time zone, which it needs "
             "for the UTC times modern archives carry.",
    ),
    Package(
        "fat95", "PC disks and memory sticks (fat95)",
        "Reads and writes FAT12, FAT16 and FAT32 as ordinary Amiga volumes: a "
        "USB memory stick appears on Workbench when plugged in, and so does "
        "the SD card's own Emu68 boot partition, with config.txt on it.",
        category=Category.FILES,
        download=Download(
            #  GitHub rather than Aminet: Aminet's copy is named after its
            #  release date and deleted when the next one is uploaded, so an
            #  Aminet path stops working at the next release. Byte for byte
            #  the same file.
            "https://github.com/pulchart/fat95/releases/download/v20261218/"
            "fat95.v20261218.lha",
            #  The handler in its 68020+ tier, under the name every mountlist
            #  - and Poseidon's mass storage class - asks for. ptable.library
            #  is how it finds a partition on a whole disk; without it only
            #  a mountlist giving the exact geometry would work. The small
            #  build is the one its installer picks; the full one writes
            #  debug messages to the serial port.
            (("fat95/l/68020/fat95", "L"),
             ("fat95/libs/small/68020/ptable.library", "Libs"),
             ("fat95/c/lsptres", "C")),
            #  In Storage, mounted by double clicking it, not at every boot:
            #  mounting the whole SD card through Emu68's driver with a file
            #  system released the day before is not something to do to a
            #  machine unasked, and nothing on the card needs it to boot.
            write=(Written("EMU68", "Storage/DOSDrivers",
                           BOOT_PARTITION_MOUNTLIST),),
            retool=(("fat95/DOSDrivers/CF0.info", "Storage/DOSDrivers",
                     "EMU68.info", "C:Mount"),),
            source="https://github.com/pulchart/fat95/releases"),
        note="fat95 5.2. USB sticks need nothing more: Poseidon's mass "
             "storage class already names L:fat95 for FAT. Double click "
             "Storage/DOSDrivers/EMU68 to mount the SD card's boot partition; "
             "it is read-only unless the card lets the Amiga write to the "
             "whole SD card.",
        evidence=("L/fat95",),
    ),
    Package(
        "zorro", "Zorro (file manager and desktop)",
        "A file manager and optional desktop for AmigaOS 3.2: one window with "
        "list and icon views, two panes and tabs, archives that open like "
        "folders, and FTP, SFTP and SMB servers. It takes over the Workbench "
        "desktop at boot, and Workbench keeps running underneath.",
        category=Category.FILES,
        #  Version 1.71, the build without AmiSSL and Zip, 1027603 bytes by
        #  the release's own listing. The author states no licence, so it is
        #  fetched from the release and never bundled. The files are those
        #  Install-Zorro copies into SYS:Utilities (it makes no drawer of
        #  its own), the Shell commands it offers for C:, and the icon themes.
        #  The start script is what it writes for its recommended choice, the
        #  desktop: Zorro has to be running before the programs that make
        #  AppIcons, hence the wait for its port.
        download=Download(
            "https://github.com/DeltaSoft-Amiga/Zorro/releases/download/v1.71/"
            "Zorro-1.71-small.lha",
            (("Zorro-1.71/Zorro", "Utilities"),
             ("Zorro-1.71/Zorro.info", "Utilities"),
             ("Zorro-1.71/Zorro.sftp", "Utilities"),
             ("Zorro-1.71/Zorro.smb", "Utilities"),
             ("Zorro-1.71/Zorro.guide", "Utilities"),
             ("Zorro-1.71/Zorro.guide.info", "Utilities"),
             ("Zorro-1.71/ZorroUpdate", "Utilities"),
             ("Zorro-1.71/ZorroUpdate.info", "Utilities"),
             ("Zorro-1.71/ZorroMeter", "Utilities"),
             ("Zorro-1.71/ZorroMeter.info", "Utilities"),
             ("Zorro-1.71/ZorroNet", "Utilities"),
             ("Zorro-1.71/ZorroNet.info", "Utilities"),
             ("Zorro-1.71/ZorroTheme", "Utilities"),
             ("Zorro-1.71/ZorroTheme.info", "Utilities"),
             ("Zorro-1.71/Themes", "Utilities/Themes"),
             ("Zorro-1.71/Licences", "Utilities/Licences"),
             ("Zorro-1.71/C", "C")),
            write=(Written("Zorro", "WBStartup", ZORRO_START,
                           choice=("start", "desktop")),
                   Written("Zorro", "WBStartup", ZORRO_WINDOW_START,
                           choice=("start", "window")),
                   Written("ZorroMeter", "WBStartup", ZORRO_METER_START,
                           choice=("meter", "yes")),
                   Written("Zorro.prefs", "Prefs/Env-Archive/Zorro",
                           "# Zorro settings\nIconTheme=\n")),
            icons=(Icon("Zorro-1.71/Zorro-Startup.info", "WBStartup",
                        "Zorro.info",
                        ("STARTPRI=100", "DELAY=1", "WINDOW=NIL:"),
                        choice=("start", "desktop", "window")),
                   Icon("Zorro-1.71/Zorro-Startup.info", "WBStartup",
                        "ZorroMeter.info",
                        ("STARTPRI=-99", "DONOTWAIT=", "WINDOW=NIL:"),
                        choice=("meter", "yes"))),
            source="https://github.com/DeltaSoft-Amiga/Zorro/releases"),
        #  Its own installer asks where to put it, how to start it and about
        #  the optional parts, and is run on the first boot or left staged.
        staged=Download(
            "https://github.com/DeltaSoft-Amiga/Zorro/releases/download/v1.71/"
            "Zorro-1.71-small.lha",
            stage=STAGING + "/Zorro",
            source="https://github.com/DeltaSoft-Amiga/Zorro/releases"),
        #  Install-Zorro's start question, answered as it recommends, and its
        #  meter question, which it answers yes: here the default is no, so
        #  that a card built before the question existed comes out the same.
        choices=(
            Choice("start", "How Zorro starts",
                   (Option("desktop", "Desktop",
                           "Zorro replaces the Workbench desktop at boot: "
                           "the disks, icons left out, AppIcons and the "
                           "Tools menu. Workbench keeps running underneath. "
                           "Recommended."),
                    Option("window", "File manager window",
                           "Zorro opens its window when Workbench starts "
                           "and leaves the desktop to Workbench."),
                    Option("none", "Not started",
                           "Nothing in WBStartup; open Zorro from "
                           "SYS:Utilities.")),
                   "desktop"),
            Choice("meter", "Start ZorroMeter with Workbench",
                   (Option("no", "No"),
                    Option("yes", "Yes",
                           "Clock, processor, memory, disks and network at "
                           "the edge of the screen. The weather needs a "
                           "TCP/IP stack.")),
                   "no"),
        ),
        needs_cpu=Cpu.M68020,
        clashes=(
            Clash('dopus5',
                  why='Zorro\'s guide says that on CaffeineOS it can be the '
                      'desktop "in the place of Directory Opus Magellan"; '
                      'it does not say the two cannot run together, so '
                      'avoid running both as the desktop.',
                  source='https://github.com/DeltaSoft-Amiga/Zorro/blob/'
                         'master/Zorro.guide'),
        ),
        note="Version 1.71, fetched from its author's release: no licence is "
             "stated, so it is not bundled. It needs 4 MB of Fast RAM and the "
             "ReAction classes of AmigaOS 3.2, and starts as the Workbench "
             "desktop; delete WBStartup/Zorro to undo that. The author has "
             "tested it in emulation only, not yet on a real Amiga or a "
             "PiStorm. The start mode and the meter are chosen here; its own "
             "installer, staged in Storage/Install and run on the first "
             "boot, asks them itself. It works better with a TCP/IP stack "
             "(FTP, SFTP, SMB), "
             "AmiSSL 5 (SFTP), XAD (archives) and LhA (making .lha files); "
             "none is required.",
        evidence=("Utilities/Zorro",),
        os_advice=(
            OsAdvice(below='3.2', on=('3.5', '3.9'),
                     why='It is for AmigaOS 3.2 and newer, not 3.1 or 3.9.',
                     source='https://github.com/DeltaSoft-Amiga/Zorro/blob/master/docs/DESIGN.md'),
        ),
    ),
    Package(
        "pcmciacd", "PCMCIA CD-ROM drive (PcmciaCD)",
        "Aidan Holmes' driver for Sony's PCMCIA CD-ROM drives - the PCGA-CD51 "
        "and its relatives - which plug straight into the PCMCIA slot of an "
        "A600 or A1200 and need no power of their own. Taking the card out "
        "reads as ejecting the CD.",
        category=Category.FILES,
        download=Download(
            "driver/media/PcmciaCD.lha",
            (("Pcmciacd/pcmciacd.device", "Devs"),),
            #  In Storage, mounted by double clicking it: nothing touches the
            #  slot at boot unless it is moved to DEVS:DOSDrivers.
            write=(Written("PCD0", "Storage/DOSDrivers",
                           PCMCIA_CD_MOUNTLIST),),
            retool=(("Pcmciacd/CD0.info", "Storage/DOSDrivers", "PCD0.info",
                     "C:Mount"),)),
        #  Its author recommends CardReset. CardReset recommends CardPatch,
        #  but that is advice two steps removed rather than something the
        #  driver needs, and on the 3.2 ROM CardPatch will not start - so it
        #  is a choice of its own, not dragged in with the driver.
        requires=("amicdfs", "cardreset"),
        needs_pcmcia=True,
        note="Double click Storage/DOSDrivers/PCD0 to mount the drive, or "
             "move it to Devs/DOSDrivers to have it mounted at every boot. "
             "Reported working: Sony PCGA-CD51, CRX75A (16-bit switch on) and "
             "PCGA-DVD51.",
        evidence=("Devs/pcmciacd.device",),
    ),
    Package(
        "amicdfs", "AmiCDFS",
        "A CD-ROM file system, for a drive whatever port it is on. PcmciaCD's "
        "author names it for Workbench 3.1, whose own CDFileSystem is too old, "
        "and for 3.2.3, whose CDFileSystem hangs with that driver.",
        category=Category.SYSTEM,
        download=Download("disk/cdrom/amicdfs240.lha",
                          (("AmiCDFS2/L/AmiCDFS", "L"),)),
        support_only=True,
        evidence=("L/AmiCDFS",),
    ),
    Package(
        "cardpatch", "CardPatch",
        "Fixes bugs in the A600's and A1200's PCMCIA support: with a card in "
        "the slot and nothing using it the machine slows down, and a card is "
        "not reset when it is plugged in.",
        category=Category.SPEED,
        download=Download("util/boot/CardPatch.lha", (("CardPatch", "C"),)),
        startup=("C:CardPatch",),
        needs_pcmcia=True,
        evidence=("C/CardPatch",),
        os_advice=(
            OsAdvice(on=('3.2',),
                     why="It patches the card.resource of older Kickstarts, "
                         "and on the 3.2 ROM it refuses to start: booted in "
                         "FS-UAE with the A1200 3.2 ROM it returns 10, which "
                         "stopped S:User-Startup. The AmigaOS 3.2 FAQ "
                         "recommends CardReset, alone, for the A1200's "
                         "PCMCIA problems.",
                     source='https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt'),
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/boot/CardPatch.readme'),
        ),
    ),
    Package(
        "cardreset", "CardReset",
        "Resets the card in the PCMCIA slot, as unplugging it and plugging it "
        "back in would. PcmciaCD's author recommends it for a drive that stops "
        "answering.",
        category=Category.SPEED,
        download=Download("util/boot/CardReset.lha", (("CardReset", "C"),)),
        #  Not started at boot: it returns an error when another driver owns
        #  the card, and in S:User-Startup that would stop every line after.
        #  Its readme recommends CardPatch rather than needing it, and on
        #  AmigaOS 3.2 - whose FAQ recommends CardReset alone - requiring it
        #  ticked the very patch the advice then warned against.
        needs_pcmcia=True,
        note="Run CardReset from a Shell when a PCMCIA card stops answering.",
        evidence=("C/CardReset",),
        os_advice=(
            OsAdvice(below='2.0',
                     why='It needs AmigaOS 2.0 or newer.',
                     source='https://aminet.net/util/boot/CardReset.readme'),
        ),
    ),
    Package(
        "muiunarc", "MUIUnArc",
        "A window for XAD: drop an archive on it, see what is inside, and "
        "unpack all of it or just the files you pick. Disk archives such as "
        "DMS included.",
        category=Category.FILES,
        download=Download("util/arc/MUIUnArc.lha",
                          (("MUIUnArc", "Utilities"),
                           ("MUIUnArc.info", "Utilities"))),
        #  It will not open without every one of these: it says so for each
        #  library in turn and quits.
        requires=("mui", "mcc_nlist", "xad", "xfd", "xvs"),
        note="Version 45.14. Set it as the default tool of an archive's icon, "
             "or give its icon a DEST tool type for where to unpack to.",
    ),
    Package(
        "picturedt43", "picture.datatype V43",
        "The 24-bit picture.datatype that every modern picture datatype is "
        "written for. Workbench 3.1's own is V40, and WarpJPEG, WarpPNG and "
        "akGIF will not load on it.",
        category=Category.SYSTEM,
        #  From the Picasso96 archive this catalogue already fetches. Its own
        #  installer calls this file "absolutely required" and installs it
        #  over anything older than V44 - which is Workbench 3.1's alone.
        download=Download(
            "driver/video/Picasso96.lha",
            (("Picasso96Install/Classes/DataTypes/picture.datatype",
              "Classes/DataTypes"),)),
        support_only=True,
        os_advice=(
            OsAdvice(on=('3.2', '3.5', '3.9'),
                     why='This AmigaOS already has a V43 or newer picture.datatype.',
                     source='https://aminet.net/util/dtype/WarpJPEGdt.readme',
                     provided=True),
        ),
    ),
    Package(
        "warpjpeg", "JPEG pictures (WarpJPEG datatype)",
        "Lets everything that loads pictures through datatypes - MultiView, "
        "Workbench backdrops, Birdie's window patterns, web browsers - read "
        "JPEG files, progressive and Exif ones included.",
        category=Category.MEDIA,
        download=Download(
            "util/dtype/WarpJPEGdt.lha",
            (("WarpJPEGdt/Devs/Datatypes/JPEG.info", "Devs/DataTypes"),),
            #  One class per processor and one descriptor per system, each
            #  under a name of its own; the card wants the 68k ones under the
            #  names datatypes.library looks for. The 040 build is not a file
            #  but a patch its installer applies to the 020 one by running
            #  SPatch on the Amiga, which nothing here can do - so the 020
            #  build goes on, and a 68040 runs it.
            rename=(("WarpJPEGdt/Classes/Datatypes/WarpJPEG.datatype.020",
                     "Classes/DataTypes", "WarpJPEG.datatype"),
                    ("WarpJPEGdt/Devs/Datatypes/JPEG.68k",
                     "Devs/DataTypes", "JPEG"))),
        #  "picture.datatype v43 or higher" - Workbench 3.1's is V40.
        requires=("picturedt43",),
        default=True,
        note="WarpJPEG 45.17. Its descriptor is called JPEG, like the one "
             "AmigaOS 3.5 and later ship, and only replaces it where it is "
             "the newer of the two.",
        evidence=("Classes/DataTypes/WarpJPEG.datatype",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/dtype/WarpJPEGdt.readme'),
        ),
    ),
    Package(
        "warppng", "PNG pictures (WarpPNG datatype)",
        "PNG files through datatypes, alpha channel included. Workbench 3.1 "
        "and 3.9 have no PNG datatype of their own.",
        category=Category.MEDIA,
        download=Download(
            "util/dtype/WarpPNGdt.lha",
            (("WarpPNGdt/Devs/Datatypes/PNG", "Devs/DataTypes"),
             ("WarpPNGdt/Devs/Datatypes/PNG.info", "Devs/DataTypes")),
            #  The same arrangement as WarpJPEG: the 020 class, renamed.
            rename=(("WarpPNGdt/Classes/Datatypes/WarpPNG.datatype.020",
                     "Classes/DataTypes", "WarpPNG.datatype"),)),
        requires=("picturedt43",),
        default=True,
        role=ROLE_PNG_DATATYPE,
        note="WarpPNG 45.28.",
        evidence=("Classes/DataTypes/WarpPNG.datatype",),
        os_advice=(
            OsAdvice(below='3.0',
                     why='It needs AmigaOS 3.0 or newer.',
                     source='https://aminet.net/util/dtype/WarpPNGdt.readme'),
        ),
    ),
    Package(
        "akgif", "GIF pictures (akGIF datatype)",
        "GIF files through datatypes, for Workbench 3.1, which has no GIF "
        "datatype. Every later AmigaOS carries its own.",
        category=Category.MEDIA,
        #  The base class rather than a patched one: akDT_Install installs it
        #  unpatched for anything below a 68030 and builds the others with
        #  SPatch on the Amiga. The prefs program is left out - it needs
        #  wizard.library, which Workbench 3.1 does not have, and the
        #  datatype runs on its defaults without it.
        download=Download(
            "util/dtype/akGIF-dt.lha",
            (("akGIF-Datatype/classes/datatypes/akGIF.datatype",
              "Classes/DataTypes"),
             ("akGIF-Datatype/devs/Datatypes/GIF", "Devs/DataTypes"),
             ("akGIF-Datatype/devs/Datatypes/GIF.info", "Devs/DataTypes"))),
        requires=("picturedt43",),
        note="akGIF 45.95.",
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://aminet.net/util/dtype/akGIF-dt.readme'),
        ),
    ),
    *[_lumi(*spec, requires=("picturedt43",)) for spec in LUMI_FORMATS],
    Package(
        "whdload_kickstarts", "Kickstart relocation tables for WHDLoad",
        "The .RTB files WHDLoad needs beside each Kickstart image before a "
        "game that boots its own Kickstart will start.",
        category=Category.SYSTEM,
        #  WHDLoad's own documentation names this archive as where they come
        #  from; its own archive does not carry them. Without the matching
        #  .RTB, a correct Kickstart image is refused just the same.
        download=Download("util/boot/skick346.lha",
                          #  Every released Kickstart it has a table for;
                          #  the betas' are left out. Which ROMs are copied
                          #  beside them is read from these tables.
                          (("Kickstarts/kick33180.A500.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick34005.A500.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick36143.A3000.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick37175.A500.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick39106.A1200.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick40063.A600.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick40068.A1200.RTB", "Devs/Kickstarts"),
                           ("Kickstarts/kick40068.A4000.RTB", "Devs/Kickstarts"))),
        support_only=True,
    ),
    Package(
        "classact", "ClassAct 3.3",
        "The GUI classes that became ReAction, for AmigaOS 3.1, which has "
        "none. Programs written for 3.5 and later open their windows with "
        "them.",
        category=Category.SYSTEM,
        #  The final public release, v42 classes. AmigaOS 3.5, 3.9 and 3.2
        #  carry ReAction's v44 and later under the same names, and those are
        #  kept: the classes go in as a drawer, which is merged and never
        #  pushes the system's own files aside, and a file this package names
        #  is only put over the system's where it is the newer of the two.
        #  layout.gadget comes in a plain build and a 68020 one; the card
        #  wants the second under the first's name, and a file a package
        #  names for itself outranks one inside a drawer it merges.
        download=Download("dev/gui/classact33.lha",
                          (("Classes", "Classes"),
                           ("Prefs/ClassAct", "Prefs"),
                           ("Prefs/ClassAct.info", "Prefs")),
                          rename=(("Classes/gadgets/layout.gadget.020",
                                   "Classes/Gadgets", "layout.gadget"),)),
        support_only=True,
        os_advice=(
            OsAdvice(on=('3.2', '3.5', '3.9'),
                     why="This AmigaOS carries ReAction, ClassAct's successor; ClassAct would put older classes over it.",
                     source='https://aminet.net/docs/help/OS35FAQ.txt https://aminet.net/docs/help/AmigaOS_3.2-FAQ.txt',
                     provided=True),
        ),
    ),
    Package(
        "wbrun", "WBRun",
        "Starts a program as though its icon had been double-clicked, from a "
        "Shell or a script. iGame uses it for games and demos that are not "
        "WHDLoad slaves, so they get their icon's settings rather than a bare "
        "Shell start.",
        category=Category.SYSTEM,
        #  AmigaOS 3.2 has C:WBLoad and 3.9 with BoingBag 2 has its own
        #  C:WBRun 45, and iGame prefers WBLoad to WBRun anyway. This is for
        #  the systems that have neither - 3.1 and 3.5. 3.9's is kept, by
        #  the rule that a package never puts an older copy over the
        #  system's own.
        download=Download("util/cli/WBRun_fix.lha",
                          (("WBRun/WBRun", "C"),
                           ("WBRun/parm.library", "Libs"))),
        support_only=True,
        note="WBRun 2.2 into C: with the parm.library it needs.",
    ),

    # ------------------------------------------- Raspberry Pi hardware
    Package(
        "emu68tools", "Emu68 tools",
        "EmuControl, to change how Emu68 translates code while the machine "
        "runs - the cache, the JIT's limits, the chip RAM slowdowns - from a "
        "window or a script; and the commands that say what the Pi "
        "underneath is doing: Emu68Info for the board, temperature, clocks "
        "and a full reset of the Pi, Emu68EDID for what the monitor "
        "reported, ListDeviceTree for the device tree.",
        category=Category.HARDWARE,
        download=Download(
            EMU68_TOOLS,
            #  Where Emu68's own installer puts them: the one program with a
            #  window in a drawer of its own, the shell commands in C: so a
            #  script can call them by name.
            (("EmuControl/EmuControl", "Tools/Emu68-Tools"),
             ("Emu68-tools.readme", "Tools/Emu68-Tools"),
             ("Emu68Info/Emu68Info", "C"),
             ("Emu68EDID/Emu68EDID", "C"),
             ("ListDeviceTree/ListDeviceTree", "C")),
            #  Contrib/ carries Emu68Info 0.1.7 and Emu68Reset as archives
            #  inside the archive. Neither is wanted: the Emu68Info above is
            #  the newer build, and "Emu68Info HARDRESET" is the same full
            #  reset of the Pi.
            source="the Emu68-tools release"),
        #  EmuControl draws its window with MUI. Everything here talks to
        #  devicetree.resource, which is part of the Emu68 kernel itself.
        requires=("mui",),
        note="EmuControl is in Tools/Emu68-Tools; Emu68Info, Emu68EDID and "
             "ListDeviceTree are in C:. \"Emu68Info HARDRESET\" restarts the "
             "Pi itself, which reloads the Kickstart and config.txt.",
        default=True,
        evidence=("C/Emu68Info", "C/ListDeviceTree"),
        emu68_only=True,
    ),
    Package(
        "rtci2c", "Real-time clock on the Pi (SetClockI2C)",
        "Sets the Amiga's clock at boot from a DS3231 or DS1307 clock module "
        "on the Raspberry Pi's second I2C bus (GPIO 44 and 45), so the date "
        "is right before the network is up - or with no network at all.",
        category=Category.HARDWARE,
        download=Download(
            EMU68_TOOLS,
            #  i2c.library drives the Pi's own I2C controller, not anything
            #  on the Amiga side; SetClockI2C is the only thing that opens it.
            (("I2C/i2c.library", "Libs"),
             ("I2C/SetClockI2C", "C")),
            source="the Emu68-tools release"),
        #  LOAD sets the system time only when what the chip returned is a
        #  real date, so a card with no module fitted reads nothing usable
        #  and leaves the clock as it was. Run in the background: booted
        #  where the Pi's I2C controller is not there to answer - in an
        #  emulator, and nobody has said what a board with nothing on GPIO
        #  44/45 does - it waited for ever and the boot never finished.
        startup=("IF EXISTS C:SetClockI2C",
                 "   Run >NIL: C:SetClockI2C LOAD",
                 "EndIF"),
        note="Only for a DS3231 or DS1307 module at address 0x68 on GPIO "
             "44/45, the bus SetClockI2C is built for. Set the clock once and "
             "store it with \"SetClockI2C SAVE\".",
        evidence=("C/SetClockI2C",),
        emu68_only=True,
    ),
    Package(
        "xhcidriver", "USB host controller driver (xhci.device)",
        "Gives the Amiga the Raspberry Pi's own USB controller. Does nothing "
        "on its own - it is the half that talks to the hardware, and the USB "
        "stack is the half that talks to Workbench.",
        category=Category.HARDWARE,
        download=Download(
            DRIVER_STACK,
            #  The archive carries xhci.device (6.x, Neptune's context
            #  interface, which Poseidon 6.x backport speaks too) and
            #  xhci-legacy.device beside it for the classic Poseidon 4.x. No
            #  stack in this catalogue is 4.x, so only the first goes on.
            (("DEVS/USBHardware/xhci.device", "Devs/USBHardware"),
             #  gic400.library is the interrupt controller every driver in
             #  this stack needs, and bcmpcie.library is the PCIe bus - which
             #  xhci.device needs for any unit above 0, the VL805 included.
             ("LIBS/gic400.library", "Libs"),
             ("LIBS/bcmpcie.library", "Libs"),
             #  Not required, but it is how anybody answers "is the controller
             #  even being seen?" without guessing.
             ("C/lspci", "C")),
            source=DRIVER_STACK_SOURCE),
        #  The controller is on the Pi, so which Pi it is decides whether
        #  there is one at all: the Pi 4 and the CM4 have xHCI, a Pi 3 has a
        #  DWC OTG controller that nothing here can drive.
        pi_models=(Pi.PI4, Pi.CM4),
        #  1.1 is what maps the PCIe window into the lower 4 GB, without which
        #  the VL805 cannot be reached.
        min_emu68=(1, 1),
        needs_cpu=Cpu.M68020,
        #  Nobody wants a host controller driver for its own sake; it is here
        #  because the USB stack cannot work without one.
        support_only=True,
        note="Experimental: its own authors warn that data corruption is "
             "possible in edge cases, so do not put anything irreplaceable on "
             "a USB drive.",
    ),
    Package(
        "poseidon", "USB stack (Poseidon)",
        "USB on the Amiga: keyboards, mice, memory sticks, network adapters, "
        "audio, printers and MIDI, with the Trident control panel to see them "
        "in. Twenty-nine class drivers, brought back to 68k from the version "
        "that has been developed in AROS since.",
        category=Category.HARDWARE,
        role=ROLE_USB_STACK,
        download=Download(
            #  Filled in from ``per_cpu`` below; the publisher builds one
            #  archive per processor rather than one archive holding three.
            "",
            (("Libs/poseidon.library", "Libs"),
             ("Classes/USB", "Classes/USB"),
             ("C", "C"),
             ("Prefs/Trident", "Prefs"),
             ("Prefs/Trident.info", "Prefs"),
             ("Prefs/Presets/Poseidon", "Prefs/Presets/Poseidon"),
             #  Lets datatypes.library recognise a saved Poseidon preferences
             #  file, and gives it an icon where DefIcons is running.
             ("Devs/DataTypes/PSD", "Devs/DataTypes"),
             ("Icons/def_PSD.info", "Prefs/Env-Archive/Sys"),
             #  The safe-eject menu. A USB drive pulled out with a write still
             #  buffered loses the write, so this is not an ornament.
             ("WBStartup/USBEject", "WBStartup"),
             ("WBStartup/USBEject.info", "WBStartup")),
            #  The translations are deliberately left out: their drawers are
            #  named in the languages they are for - "espanol", "francais" -
            #  and those names do not survive the trip onto an Amiga file
            #  system intact. Trident speaks English without them.
            per_cpu=(
                (Cpu.M68020.value,
                 "https://github.com/rondoval/poseidon-backport/releases/"
                 "download/v6.1/Poseidon-6.1-020.lha"),
                (Cpu.M68040.value,
                 "https://github.com/rondoval/poseidon-backport/releases/"
                 "download/v6.1/Poseidon-6.1-040.lha"),
                (Cpu.M68060.value,
                 "https://github.com/rondoval/poseidon-backport/releases/"
                 "download/v6.1/Poseidon-6.1-060.lha"),
            ),
            source="https://github.com/rondoval/poseidon-backport/releases"),
        #  Exactly what the archive's own Installer writes, with the unit
        #  number left for the build to fill in: which socket the card was
        #  built for is a fact about the Pi and the person's choice, and
        #  nothing in this catalogue can know it. A line that reached the card
        #  with {usb_unit} still in it would attach the stack to nothing, so
        #  complete_startup() writes none of them rather than that.
        startup=("C:PsdStackLoader >NIL:",
                 "C:AddUSBHardware >NIL: xhci.device {" + USB_UNIT + "}",
                 "C:AddUSBClasses >NIL:"),
        #  Trident is a MUI application; without MUI the stack still runs and
        #  the control panel does not open.
        requires=("mui", "xhcidriver"),
        pi_models=(Pi.PI4, Pi.CM4),
        min_emu68=(1, 1),
        needs_cpu=Cpu.M68020,
        note="Off by default: the driver underneath it is experimental.",
        evidence=("Libs/poseidon.library", "C/PsdStackLoader"),
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://github.com/rondoval/poseidon-backport'),
        ),
    ),
    Package(
        "neptune", "USB stack (Neptune)",
        "USB on the Amiga: keyboards, mice, memory sticks, network adapters, "
        "audio, printers, MIDI and Bluetooth adapters, with the Neptune USB "
        "control panel to see them in. The maintained successor to the "
        "Poseidon backport, by the same author.",
        category=Category.HARDWARE,
        role=ROLE_USB_STACK,
        download=Download(
            "",
            (("LIBS/neptune.library", "Libs"),
             ("LIBS/VHI", "Libs/VHI"),
             ("DEVS/USBClasses", "Devs/USBClasses"),
             #  Lets datatypes.library recognise a saved preferences file,
             #  and gives it an icon where DefIcons is running.
             ("DEVS/DataTypes", "Devs/DataTypes"),
             ("Icons/def_Neptune.info", "Prefs/Env-Archive/Sys"),
             ("C", "C"),
             ("Prefs/NeptuneUSB", "Prefs"),
             ("Prefs/NeptuneUSB.info", "Prefs"),
             ("Prefs/Presets/Neptune", "Prefs/Presets/Neptune"),
             #  The safe-eject menu. A USB drive pulled out with a write still
             #  buffered loses the write, so this is not an ornament. In the
             #  68060 archive this one member fails its checksum, so unpack()
             #  leaves it out with a warning and that card has the icon only.
             ("WBStartup/USBEject", "WBStartup"),
             ("WBStartup/USBEject.info", "WBStartup")),
            #  The translations are left out, for the reason Poseidon's are:
            #  their drawers are named in the languages they are for. The
            #  optional camera and radio tools in Tools are left out too.
            per_cpu=NEPTUNE_ARCHIVES,
            source="https://github.com/rondoval/neptune-usb-stack/releases"),
        staged=Download(
            "", stage=STAGING + "/Neptune", per_cpu=NEPTUNE_ARCHIVES,
            source="https://github.com/rondoval/neptune-usb-stack/releases"),
        #  One command attaches the stack to the host controller and loads
        #  its classes. The unit is the socket the card was built for, filled
        #  in by the build; with it missing no line is written.
        startup=("C:USBStart >NIL: xhci.device {" + USB_UNIT + "}",),
        #  The control panel is a MUI application; without MUI the stack
        #  still runs and the panel does not open.
        requires=("mui", "xhcidriver"),
        pi_models=(Pi.PI4, Pi.CM4),
        min_emu68=(1, 1),
        needs_cpu=Cpu.M68020,
        note="Off by default: the driver underneath it is experimental. Use "
             "this rather than Poseidon; it is the one that carries "
             "Bluetooth adapters.",
        evidence=("Libs/neptune.library", "C/USBStart"),
        os_advice=(
            OsAdvice(below='3.1',
                     why='It needs AmigaOS 3.1 or newer.',
                     source='https://github.com/rondoval/neptune-usb-stack'),
        ),
    ),
    Package(
        "harald", "Bluetooth (Harald)",
        "Bluetooth for the Amiga: keyboards, mice and game controllers, and "
        "sound to Bluetooth headphones through AHI, with a preferences "
        "program to pair them. It talks to the Pi's own wireless chip, or "
        "to a USB Bluetooth adapter through the Neptune USB stack.",
        category=Category.HARDWARE,
        download=Download(
            "",
            #  What Install-Harald copies, less the SDK. The firmware goes
            #  with its licences, which the vendors' terms ask to travel
            #  with it, although the installer leaves them behind.
            (("LIBS/harald.library", "Libs"),
             ("C/Harald", "C"),
             ("DEVS/Harald/Services", "Devs/Harald/Services"),
             ("Firmware", "Devs/Firmware"),
             ("Prefs/Harald", "Prefs"),
             ("Prefs/Harald.info", "Prefs")),
            #  The driver for the built-in chip is loaded from its drawer
            #  whether or not there is a chip to find, so it goes only on
            #  the Pis that have this one.
            pi_items=(("DEVS/Harald/Transports/btuart.device",
                       "Devs/Harald/Transports", (Pi.PI4, Pi.CM4)),),
            #  Inert without AHI: the sound driver and its mode file.
            with_items=(("DEVS/AHI/harald.audio", "Devs/AHI", "ahi"),
                        ("DEVS/AudioModes/HARALD", "Devs/AudioModes", "ahi")),
            per_cpu=HARALD_ARCHIVES,
            source="https://github.com/rondoval/harald/releases"),
        staged=Download(
            "", stage=STAGING + "/Harald", per_cpu=HARALD_ARCHIVES,
            source="https://github.com/rondoval/harald/releases"),
        startup=("C:Harald >NIL: start",),
        #  The adapter has to be attached before Harald looks for it.
        after=("neptune",),
        #  The preferences program is a MUI application.
        requires=("mui",),
        pi_models=(Pi.PI4, Pi.CM4),
        min_emu68=(1, 1),
        needs_cpu=Cpu.M68020,
        clashes=(
            Clash('poseidon',
                  why='A USB Bluetooth adapter works only through '
                      'Neptune\'s bthci class, which Poseidon does not have. '
                      'Choose Neptune instead of Poseidon.',
                  source='https://github.com/rondoval/harald',
                  refused=True),
        ),
        note="Off by default. For a USB adapter, also tick Neptune. The "
             "built-in chip has been tested on a Compute Module 4 only. "
             "Sound needs AHI.",
        evidence=("C/Harald", "Libs/harald.library"),
        os_advice=(
            OsAdvice(below='3.2',
                     why='It is made for AmigaOS 3.2.',
                     source='https://github.com/rondoval/harald'),
        ),
    ),
    Package(
        "genet", "The Pi's Ethernet socket as an Amiga network card",
        "Gigabit Ethernet: the socket on the Raspberry Pi 4 or CM4, handed to "
        "the Amiga as an ordinary network device. A cable rather than the "
        "WiFi, and whichever TCP/IP stack is on the card talks to it the same "
        "way.",
        category=Category.NETWORK,
        requires_role=(ROLE_TCP_IP_STACK,),
        download=Download(
            DRIVER_STACK,
            #  One driver serves every stack: lwip-amiga through its netdev
            #  interface, Roadshow, AmiTCP and Miami through SANA-II.
            (("DEVS/Networks/genet.device", "Devs/Networks"),
             #  The interrupt controller library every driver in this stack
             #  needs. An Emu68 carrying its own copy uses that one instead,
             #  and this file is simply never opened.
             ("LIBS/gic400.library", "Libs"),
             #  How anybody answers "is it seeing any packets?" without
             #  guessing.
             ("C/genet-stats", "C"),
             #  The driver's own counters and link state, which work beside
             #  either interface.
             ("C/netdev-stats", "C")),
            #  The interface file in the format of the stack on the card:
            #  Roadshow's keys as the driver's documentation gives them, or
            #  lwip-amiga's own, which names the device and takes DHCP as
            #  the default.  lwip-amiga accepts the first form too, but only
            #  by ignoring the keys that tune Roadshow's buffers.
            write=(Written("genet", "Devs/NetInterfaces",
                           "# Written by the PiStorm imager.\n"
                           "# The Pi's own Ethernet socket, as installed by "
                           "the network card package.\n"
                           "device=genet.device\n"
                           "unit=0\n"
                           "{net_if_sana}"
                           "debug=no\n"
                           "iprequests=512\n"
                           "writerequests=64\n"
                           "arprequests=8\n"
                           "requiresinitdelay=no\n"
                           "copymode=fast\n",
                           not_with=("lwip", "aminetxduo"),
                           because="lwip-amiga reads its own format and "
                                   "AmiNetXDuo wants the driver's path, "
                                   "written instead"),
                   Written("genet", "Devs/NetInterfaces",
                           "; Written by the PiStorm imager.\n"
                           "; The Pi's own Ethernet socket, as installed by "
                           "the network card package.\n"
                           "DEVICE=genet.device\n"
                           "UNIT=0\n"
                           "{net_if_lwip}",
                           only_with=("lwip",)),
                   #  The same keys Roadshow reads, the driver named by its
                   #  path because AmiNetXDuo looks a bare name up in Devs:
                   #  only. The priority keeps the default route on the
                   #  cable where the Wi-Fi is on the card as well.
                   Written("genet", "Devs/NetInterfaces",
                           "; Written by the PiStorm imager.\n"
                           "; The Pi's own Ethernet socket, as installed by "
                           "the network card package.\n"
                           "DEVICE=DEVS:Networks/genet.device\n"
                           "UNIT=0\n"
                           "{net_if_netx}"
                           "PRIORITY=10\n",
                           only_with=("aminetxduo",))),
            source=DRIVER_STACK_SOURCE),
        #  The socket is on the Pi: a Pi 3 has a 100 Mbit port on a different
        #  controller that this driver does not drive.
        pi_models=(Pi.PI4, Pi.CM4),
        #  1.1 is where Emu68 maps the memory the Ethernet controller is
        #  reached through.
        min_emu68=(1, 1),
        note="Needs a TCP/IP stack, the same as any other network card. On a "
             "card that also has the Pi's WiFi installed, both are described "
             "in Devs/NetInterfaces and Roadshow brings up both; the bundled "
             "stack carries one interface at a time.",
    ),
    Package(
        "lwip", "lwip-amiga (TCP/IP stack)",
        "A modern TCP/IP stack, and the one stack here that can simply be "
        "fetched: it installs its own bsdsocket.library, which is what the "
        "browsers, the FTP clients and the IRC clients open. It brings ping, "
        "traceroute, arp and the Roadshow status commands with it, answers "
        "for the machine's name on the local network, and has somewhere to "
        "put DNS servers of your own.",
        category=Category.NETWORK,
        download=Download(
            DRIVER_STACK,
            (("LIBS/bsdsocket.library", "Libs"),
             ("C/AddNetInterface", "C"),
             ("C/RemoveNetInterface", "C"),
             ("C/NetShutdown", "C"),
             ("C/GetNetStatus", "C"),
             ("C/ShowNetStatus", "C"),
             ("C/netinfo", "C"),
             ("C/mdns", "C"),
             ("C/arp", "C"),
             ("C/ping", "C"),
             ("C/traceroute", "C"),
             ("C/NetLogViewer", "C"),
             ("C/NetLogViewer.info", "C"),
             ("C/NetSpeed", "C"),
             ("C/NetSpeed.info", "C"),
             #  The commented template for describing some other Ethernet
             #  card. Storage is the inactive drawer, so it can never be
             #  picked up by the boot line that globs Devs/NetInterfaces.
             ("Storage/NetInterfaces/genet", "Storage/NetInterfaces")),
            #  The stack-wide settings file, under the name the stack looks
            #  for rather than the name the archive ships it as, with the
            #  host name and DNS servers from the network settings.
            made=(Made("ENVARC/netstack.prefs.default", "netstack.prefs",
                       "Prefs/Env-Archive",
                       lambda source, _chosen, values: netconf.appended(
                           source.read_bytes(),
                           values.get(netconf.PREFS_LWIP, ""), ";"),
                       with_settings=True),),
            #  The boot script the archive's own installer writes, word for
            #  word: every interface file in the drawer, brought up quietly.
            write=(Written("Network-Startup", "S",
                           "; $VER: Network-Startup 1.0 (emu68 driver stack)\n"
                           "; Adds every interface configured in "
                           "DEVS:NetInterfaces/.\n"
                           "FailAt 30\n"
                           "C:AddNetInterface DEVS:NetInterfaces/~(#?.info) "
                           "QUIET\n"),),
            source=DRIVER_STACK_SOURCE),
        #  The same lines the archive's installer offers to add.
        startup=("IF EXISTS S:Network-Startup",
                 "   Execute S:Network-Startup",
                 "EndIF"),
        role=ROLE_TCP_IP_STACK,
        note="Installing it replaces bsdsocket.library and the Roadshow "
             "commands of the same name in C:, and there is no undo - going "
             "back means reinstalling the other stack. It drives Ethernet "
             "network cards, the Pi's own socket and its WiFi among them, but "
             "not dial-up. It carries one interface at a time.",
        evidence=("Libs/bsdsocket.library", "C/AddNetInterface"),
        clashes=(
            Clash('roadshow',
                  why="lwip-amiga replaces bsdsocket.library, so Roadshow stops working, and it overwrites Roadshow's commands in C:.",
                  source='https://github.com/rondoval/emu68-driver-stack'),
        ),
    ),
    Package(
        "aminetxduo", "AmiNetXDuo (TCP/IP stack, experimental)",
        "An open-source TCP/IP stack with IPv6, DHCPv6, encrypted "
        "connections and .local names, on Eclipse ThreadX NetX Duo. It "
        "installs its own bsdsocket.library, which is what the browsers, the "
        "FTP clients and the IRC clients open, and brings ssh, scp, fetch, "
        "ping, iperf and a set of network tools with it. It reaches the "
        "network through SANA-II drivers, the Pi's own among them, and brings "
        "up every interface described in Devs/NetInterfaces.",
        category=Category.NETWORK,
        #  The stack for a 68020 or better: the archive holds four builds and
        #  the one for a fast processor is the one placed, with the drivers
        #  left to the network card packages. Its own copies of the Pi's
        #  drivers are not used, because the card packages install the ones
        #  this tool already tests with Roadshow and lwip-amiga. The Wi-Fi
        #  tools are the ones that drive its own Wi-Fi driver and
        #  WirelessManager, and the updater fetches from the network.
        download=Download(
            "comm/net/AmiNetXDuo.lha",
            (("AmiNetXDuo/Libs/fat/bsdsocket.library", "Libs"),
             ("AmiNetXDuo/Libs/fat/usergroup.library", "Libs"),
             ("AmiNetXDuo/Libs/fat/tls.library", "Libs"),
             ("AmiNetXDuo/Devs/Internet", "Devs/Internet"),
             ("AmiNetXDuo/ReadMe", "Internet/AmiNetXDuo"),
             ("AmiNetXDuo/Docs/AmiNetXDuo.guide", "Internet/AmiNetXDuo"),
             ("AmiNetXDuo/Docs/AmiNetXDuo.guide.info",
              "Internet/AmiNetXDuo"),
             #  The settings window and the meter, where Workbench looks for
             #  such tools; the commands also stay in C:.
             ("AmiNetXDuo/C/fat/NetPrefs", "Prefs"),
             ("AmiNetXDuo/C/fat/NetMeter", "Utilities"))
            + tuple((f"AmiNetXDuo/C/fat/{name}", "C")
                    for name in AMINETXDUO_COMMANDS),
            rename=(("AmiNetXDuo/Icons/NetPrefs.info", "Prefs",
                     "NetPrefs.info"),
                    ("AmiNetXDuo/Icons/NetMeter.info", "Utilities",
                     "NetMeter.info")),
            #  Its installer writes this file and a block in User-Startup
            #  that runs it; both are written here the same way.
            write=(Written("Network-Startup", "S",
                           "; $VER: Network-Startup 1.0 (PiStorm imager)\n"
                           "; Adds every interface configured in "
                           "DEVS:NetInterfaces/.\n"
                           "FailAt 30\n"
                           "C:AddNetInterface DEVS:NetInterfaces/~(#?.info) "
                           "QUIET\n"),
                   #  The archive has no resolver file: with DHCP the lease
                   #  names the servers, so one is written only where the
                   #  person gave a server or a host name.
                   Written("name_resolution", "Devs/Internet",
                           "# Written by the PiStorm imager.\n"
                           "{net_resolver_netx}",
                           when="net_resolver_netx")),
            source="https://aminet.net/comm/net/AmiNetXDuo.readme"),
        startup=("IF EXISTS S:Network-Startup",
                 "   Execute S:Network-Startup",
                 "EndIF"),
        #  One TCP/IP stack to a card: it replaces bsdsocket.library and the
        #  network commands of the same names in C:, as lwip-amiga and
        #  Roadshow do.
        role=ROLE_TCP_IP_STACK,
        needs_cpu=Cpu.M68020,
        note="Experimental: its author calls this the first release, and "
             "it has not been run here with the Pi's network devices. The "
             "Pi's Ethernet and WiFi are described in its format, naming the "
             "genet.device and wifipi.device of the network card packages as "
             "SANA-II drivers; its own drivers for both, and its "
             "WirelessManager, are not installed. Installing it replaces "
             "bsdsocket.library and the commands of the same names in C:, "
             "and there is no undo. Open source under the MIT licence.",
        evidence=("Libs/bsdsocket.library", "C/AddNetInterface"),
        os_advice=(
            OsAdvice(below='2.4',
                     why='It needs AmigaOS 2.04 or newer.',
                     source='https://aminet.net/comm/net/AmiNetXDuo.readme'),
        ),
    ),
    Package(
        "nvme", "NVMe solid state drive (nvme.device)",
        "An NVMe SSD on the Compute Module's PCIe socket, as Amiga drives. "
        "Partitions with a Rigid Disk Block mount under their own names; "
        "FAT, NTFS and exFAT partitions mount too where the handler for them "
        "is installed.",
        category=Category.HARDWARE,
        download=Download(
            DRIVER_STACK,
            (("DEVS/nvme.device", "Devs"),
             ("LIBS/gic400.library", "Libs"),
             #  The PCIe bus itself: without it there is nothing to find the
             #  drive on.
             ("LIBS/bcmpcie.library", "Libs"),
             ("C/nvmeinfo", "C"),
             ("C/nvmeadm", "C")),
            source=DRIVER_STACK_SOURCE),
        #  PCIe is the question. The Pi 4's single lane is spent on its own
        #  USB controller; the CM4 brings it out where a drive can be put on
        #  it.
        pi_models=(Pi.CM4,),
        min_emu68=(1, 1),
        needs_cpu=Cpu.M68020,
        note="Experimental, and its authors say so: data loss and corruption "
             "are still possible, so keep a backup of anything on it that "
             "matters. The drive mounts itself when the driver starts; "
             "nvmeinfo lists what was found.",
    ),

]

CATALOGUE_BY_KEY = {p.key: p for p in CATALOGUE}


def held_first(keys: Iterable[str], chipset: Chipset,
               display: Display) -> list[str]:
    """``keys`` in the order a clash between two of them is judged.

    The second of a clashing pair is the one advised against - so what the
    display holds on comes first. Picasso96 on an RTG screen is not the
    user's to leave off, and a clash with it belongs on the other package:
    BlazeWCP, not Picasso96. The rest keep the order they were given.
    """
    keys = list(keys)

    def held(key: str) -> bool:
        package = CATALOGUE_BY_KEY.get(key)
        return bool(package and package.essential
                    and package.suits(chipset, display))
    return [k for k in keys if held(k)] + [k for k in keys if not held(k)]


def recommended_for(role: str) -> str | None:
    """The package brought in where something needs ``role`` done and
    nothing chosen does it: the one marked recommended, else the first."""
    members = [p for p in CATALOGUE if p.role == role]
    pick = next((p for p in members if p.default), None) \
        or (members[0] if members else None)
    return pick.key if pick else None


def roles_needed(keys: Iterable[str]) -> set[str]:
    """The jobs ``keys`` and what they require need some package to do."""
    seen: set[str] = set()
    roles: set[str] = set()

    def walk(key: str) -> None:
        package = CATALOGUE_BY_KEY.get(key)
        if package is None or key in seen:
            return
        seen.add(key)
        roles.update(package.requires_role)
        for need in package.requires:
            walk(need)

    for key in keys:
        walk(key)
    return roles


def depends_on(other: str, key: str, chosen: Iterable[str],
               release: tuple[int, ...] | None = None) -> bool:
    """Whether ``other`` cannot work once ``key`` is taken off the card.

    True where ``other`` requires ``key`` outright, and where it requires a
    job ``key`` does and no other chosen package does it.
    """
    package = CATALOGUE_BY_KEY.get(key)
    if package is None or other == key:
        return False
    rest = [c for c in chosen if c != key]
    if key in expand([other], release, have=rest):
        return True
    return bool(package.role) and package.role in roles_needed([other]) \
        and not any(getattr(CATALOGUE_BY_KEY.get(c), "role", "")
                    == package.role for c in rest if c != other)


def config_minimums(keys: Iterable[str]) -> dict[str, int]:
    """The largest minimum each config.txt setting is given by ``keys``."""
    out: dict[str, int] = {}
    for key in keys:
        package = CATALOGUE_BY_KEY.get(key)
        if package is None:
            continue
        for setting, smallest in package.config_minimums:
            out[setting] = max(smallest, out.get(setting, smallest))
    return out


def expand(keys: Iterable[str],
           release: tuple[int, ...] | None = None,
           have: Iterable[str] = ()) -> list[str]:
    """``keys`` plus everything they require, dependencies first.

    Order matters: a dependency's files should be on the card, and its lines
    in ``S:User-Startup``, before whatever needs it.

    ``have`` is what is on the card already and is not added again: a job
    it does satisfies a ``requires_role``, so a network client ticked beside
    a stack that is already chosen does not bring the other one.

    A requirement ``release`` - the AmigaOS being installed - carries itself
    is met by it, and left out: putting the catalogue's older copy over the
    release's own is the opposite of what was needed. One named in ``keys``
    is kept: that was asked for by name.
    """
    keys = settle_alternatives(keys)
    out: list[str] = []
    named = set(keys)

    def add(key: str, seen: tuple[str, ...] = ()) -> None:
        if key in out or key in seen:
            return                      # already added, or a cycle
        package = CATALOGUE_BY_KEY.get(key)
        if package is None:
            return
        if seen and key not in named and package.provided_by(release):
            return
        for need in package.requires:
            add(need, seen + (key,))
        for role in package.requires_role:
            provider = who_does(role)
            if provider is not None:
                add(provider, seen + (key,))
        if key not in out:
            out.append(key)

    def who_does(role: str) -> str | None:
        """The package to add so that ``role`` is done; None when something
        chosen or already on the card does it."""
        named_here = next((k for k in keys if k in CATALOGUE_BY_KEY
                           and CATALOGUE_BY_KEY[k].role == role), None)
        if named_here is not None:
            return named_here
        if any(getattr(CATALOGUE_BY_KEY.get(k), "role", "") == role
               for k in list(have) + out):
            return None
        return recommended_for(role)

    for key in keys:
        add(key)
    #  A requirement that has a rival of its own among the named packages
    #  wins: the package that needs it cannot work with the other one, and
    #  the pair is reported by required_rivals.
    needed = _required_by_others(out)
    for key in list(out):
        package = CATALOGUE_BY_KEY.get(key)
        if package is None or package.role not in EXCLUSIVE_ROLES \
                or key in needed:
            continue
        if any(CATALOGUE_BY_KEY[n].role == package.role for n in needed):
            out.remove(key)
    return _after_what_they_follow(out)


def _required_by_others(keys: Iterable[str]) -> set[str]:
    """What the packages in ``keys`` require, other than themselves."""
    needed: set[str] = set()

    def walk(key: str) -> None:
        package = CATALOGUE_BY_KEY.get(key)
        for need in package.requires if package else ():
            if need not in needed:
                needed.add(need)
                walk(need)

    for key in keys:
        walk(key)
    return {n for n in needed if n in CATALOGUE_BY_KEY}


def required_rivals(keys: Iterable[str]) -> list[str]:
    """Where a package needs one of two exclusive alternatives and the other
    one is chosen, one sentence for each pair."""
    keys = list(keys)
    named = [k for k in keys if k in CATALOGUE_BY_KEY]
    needed = _required_by_others(named)
    out: list[str] = []
    for need in sorted(needed):
        role = CATALOGUE_BY_KEY[need].role
        if role not in EXCLUSIVE_ROLES:
            continue
        for key in named:
            rival = CATALOGUE_BY_KEY[key]
            if key != need and rival.role == role and key not in needed:
                needer = next(CATALOGUE_BY_KEY[k].label for k in named
                              if need in _required_by_others([k]))
                out.append(f"{needer} needs {CATALOGUE_BY_KEY[need].label}, "
                           f"which cannot be on a card with "
                           f"{rival.label}: only one {role} can be.")
    return out


def for_own_installer(package: Package) -> Package:
    """``package`` as it is placed when its own installer is to run: the
    archive staged whole, and no startup lines, which the installer writes."""
    if package.staged is None:
        return package
    return dataclasses.replace(package, download=package.staged, startup=())


def settle_alternatives(keys: Iterable[str]) -> list[str]:
    """``keys`` with only the first of any set of exclusive alternatives.

    Two USB stacks cannot both be on a card, whatever asked for them: a saved
    setup, a command line or a page that was not told. The first named wins.
    """
    out: list[str] = []
    taken: dict[str, str] = {}
    for key in keys:
        package = CATALOGUE_BY_KEY.get(key)
        if package is not None and package.role in EXCLUSIVE_ROLES:
            if taken.setdefault(package.role, key) != key:
                continue
        out.append(key)
    return out


def refused_pairs(keys: Iterable[str]) -> list[str]:
    """Why ``keys`` cannot all be on one card, one sentence for each pair."""
    keys = list(keys)
    chosen = expand(keys)
    out: list[str] = required_rivals(keys)
    taken: dict[str, Package] = {}
    for key in keys:
        named = CATALOGUE_BY_KEY.get(key)
        if named is None or named.role not in EXCLUSIVE_ROLES:
            continue
        first = taken.setdefault(named.role, named)
        if first.key != key:
            out.append(f"{first.label} cannot be on a card with "
                       f"{named.label}: only one {named.role} can be.")
    for key in chosen:
        package = CATALOGUE_BY_KEY[key]
        for clash in package.clashes:
            if clash.refused and clash.other in chosen:
                other = CATALOGUE_BY_KEY[clash.other]
                out.append(f"{package.label} cannot be installed with "
                           f"{other.label}: {clash.why}")
    return out


def _after_what_they_follow(keys: list[str]) -> list[str]:
    """``keys`` reordered so each package comes after those it names in
    ``after``, where they are present."""
    present = set(keys)
    out: list[str] = []

    def emit(key: str, seen: tuple[str, ...] = ()) -> None:
        if key in out or key in seen:
            return
        package = CATALOGUE_BY_KEY.get(key)
        for earlier in (package.requires + package.after) if package else ():
            if earlier in present:
                emit(earlier, seen + (key,))
        if key not in out:
            out.append(key)

    for key in keys:
        emit(key)
    return out


def wants_setting(keys: Iterable[str], name: str) -> bool:
    """Whether anything chosen has a startup line the hardware must fill in.

    Asked rather than assumed, so the question a card has to answer - which
    USB socket, here - is put only where something actually needs the answer,
    and is found by looking at the catalogue rather than by naming a package.
    """
    marker = "{" + name + "}"
    return any(marker in line
               for key in expand(list(keys))
               for line in (CATALOGUE_BY_KEY[key].startup
                            if key in CATALOGUE_BY_KEY else ()))


def in_category(category: Category) -> list[Package]:
    return [p for p in CATALOGUE if p.category is category]


# ------------------------------------------------------------ downloads

def cache_dir() -> Path:
    from .emu68 import cache_dir as emu68_cache
    folder = emu68_cache() / "packages"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _extractor() -> list[str] | None:
    for command in (["7z", "x", "-y"], ["7za", "x", "-y"], ["lha", "-xw"]):
        if shutil.which(command[0]):
            return command
    return None


def download_archive(package: Package, progress: Progress,
                     cpu: Cpu | None = None,
                     kernel: str = "") -> Path | None:
    """Fetch a package's archive, reusing the cached copy when there is one."""
    download = package.archive(cpu, kernel)
    if download is None:
        return None
    if download.asset:
        download = _newest_asset(package, download, progress)
        if download is None:
            return None
    target = cache_dir() / download.filename
    #  The cache is keyed on the file name, and two publishers can use the
    #  same one: moving WHDLoad from Aminet to its author's site changed
    #  nothing at all, because both serve "WHDLoad_usr.lha" - so cards went
    #  on being built from a 2007 archive that was already in the cache.
    #  Remember where a copy came from, and fetch again when that changes.
    note = target.with_name(target.name + ".source")
    if target.exists() and target.stat().st_size:
        came_from = note.read_text().strip() if note.exists() else ""
        if came_from == download.url or download.manual:
            progress.log(f"  {package.label}: using cached "
                         f"{target.name} ({human_size(target.stat().st_size)})")
            return target
        progress.log(f"  {package.label}: the cached {target.name} came from "
                     f"{came_from or 'somewhere unrecorded'}, so it is being "
                     f"fetched again")
    if download.manual:
        progress.log(f"  {package.label}: {target.name} is not in the cache, "
                     f"and it cannot be downloaded automatically. Fetch it "
                     f"from {download.source} and put it in "
                     f"{cache_dir()}, then build again. Skipped.")
        return None
    progress.log(f"  {package.label}: downloading {download.url}")
    request = urllib.request.Request(download.url,
                                     headers={"User-Agent": USER_AGENT})
    temporary = target.with_suffix(target.suffix + ".part")
    try:
        with urllib.request.urlopen(request, timeout=60) as response, \
                open(temporary, "wb") as out:
            shutil.copyfileobj(response, out)
            declared = response.headers.get("Content-Length")
        #  A download that stops early is still a file, and caching it means
        #  every build afterwards fails to unpack an archive that looks like
        #  it is already there. Check the length while the answer is at hand.
        written = temporary.stat().st_size
        if declared is not None and written != int(declared):
            temporary.unlink(missing_ok=True)
            progress.log(f"  {package.label}: download stopped early "
                         f"({human_size(written)} of {human_size(int(declared))}"
                         f"), not kept")
            return None
    except Exception as error:                    # noqa: BLE001 - reported
        temporary.unlink(missing_ok=True)
        progress.log(f"  {package.label}: download failed ({error}), skipped")
        return None
    temporary.replace(target)
    note.write_text(download.url + "\n")
    progress.log(f"  {package.label}: {human_size(target.stat().st_size)}")
    return target


def _newest_asset(package: Package, download: Download,
                  progress: Progress) -> Download | None:
    """The download for the newest file in a release that matches ``asset``.

    Asked of GitHub every build, because what is newest changes. Offline, the
    newest matching archive already in the cache is used rather than nothing,
    and the log says which.
    """
    pattern = re.compile(download.asset)
    request = urllib.request.Request(
        download.path, headers={"User-Agent": USER_AGENT,
                                "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            release = json.load(response)
        found = sorted((asset for asset in release.get("assets", [])
                        if pattern.fullmatch(asset.get("name", ""))),
                       key=lambda asset: asset.get("updated_at", ""))
    except Exception as error:                    # noqa: BLE001 - reported
        cached = sorted((path for path in cache_dir().glob("*")
                         if pattern.fullmatch(path.name)),
                        key=lambda path: path.stat().st_mtime)
        if not cached:
            progress.log(f"  {package.label}: could not ask GitHub for the "
                         f"newest build ({error}), and none is cached. "
                         f"Skipped.")
            return None
        progress.log(f"  {package.label}: could not ask GitHub for the "
                     f"newest build ({error}); using the cached "
                     f"{cached[-1].name}")
        return dataclasses.replace(download, path=cached[-1].name, asset="",
                                   manual=True)
    if not found:
        progress.log(f"  {package.label}: the release at {download.path} has "
                     f"no file matching {download.asset}. Skipped.")
        return None
    return dataclasses.replace(
        download, path=found[-1]["browser_download_url"], asset="")


#  The first word of an LhA header is the header size and its checksum; the
#  method identifier sits two bytes in.  These are the ones Amiga archives use.
#  The method in an LhA header, two bytes into it.
LHA_METHOD = re.compile(rb"-lh[014567]-")


def embedded_archive(path: Path) -> Path | None:
    """The LhA archive inside a self-extracting Amiga program.

    An archiver has to be distributed as one of these - you need an archiver
    to unpack an archive - so Aminet ships LhA as ``lha.run``: a small Amiga
    executable with the real archive appended. Nothing here can run an Amiga
    program, and leaving it on the card meant handing over a card with no
    archiver until somebody found and ran the extractor.

    The stub carries a tiny archive of its own (its usage text), so the
    *second* header is the payload. Returns None when the file holds nothing
    that looks like one, rather than guessing.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    starts = [found.start() - 2 for found in LHA_METHOD.finditer(data)
              if found.start() >= 2]
    if len(starts) < 2:
        return None
    out = cache_dir() / (path.stem + "-payload.lha")
    out.write_bytes(data[starts[1]:])
    return out


def _placed_as_is(path: Path) -> Path:
    """A folder holding a downloaded single file, for ``items`` to name."""
    folder = cache_dir() / (path.name + ".unpacked")
    folder.mkdir(parents=True, exist_ok=True)
    copy = folder / path.name
    if not copy.exists() or copy.stat().st_mtime < path.stat().st_mtime:
        shutil.copy2(path, copy)
    return folder


def unpack(archive: Path, progress: Progress) -> Path | None:
    """Unpack an LhA archive into the cache, once, and return the directory."""
    destination = cache_dir() / (archive.stem + ".unpacked")
    if destination.is_dir() and any(destination.iterdir()):
        #  The same trap as the archive cache, one level down: fetching a
        #  newer archive is no use if what was unpacked from the old one is
        #  handed back. Every package was correctly re-downloaded and then
        #  installed from the tree unpacked hours earlier, so a card came out
        #  carrying WHDLoad 16.8 while the archive beside it was 20.0.
        if destination.stat().st_mtime >= archive.stat().st_mtime:
            return destination
        progress.log(f"  {archive.name} has changed since it was last "
                     f"unpacked; unpacking it again")
        shutil.rmtree(destination, ignore_errors=True)
    if archive.suffix.lower() == ".run":
        payload = embedded_archive(archive)
        if payload is None:
            progress.log(f"  {archive.name} is a self-extracting program and "
                         f"no archive could be found inside it")
            return None
        progress.log(f"  {archive.name}: took the archive out of the "
                     f"self-extractor")
        archive = payload
    command = _extractor()
    if command is None:
        progress.log("  no 7z or lha available to unpack Amiga archives")
        return None
    destination.mkdir(parents=True, exist_ok=True)
    #  7-Zip wants the output directory glued to the switch, with no space.
    arguments = list(command)
    if arguments[0] in ("7z", "7za"):
        arguments.append(f"-o{destination}")
    result = subprocess.run(arguments + [str(archive)], cwd=destination,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, check=False)
    errors = result.stderr.decode("utf-8", "replace")
    damaged = _damaged_members(errors) if result.returncode != 0 else []
    if result.returncode != 0 and damaged and any(destination.iterdir()):
        #  One bad file in an archive is not a bad archive: Aminet's
        #  LoadModule carries an ExtractModule that fails its own checksum,
        #  beside a LoadModule that passes.  What failed is deleted, never
        #  used, and whatever a package needs from the rest is still checked
        #  for by name as it is installed.
        for member in damaged:
            (destination / member).unlink(missing_ok=True)
        progress.log(f"  WARNING: {archive.name} is damaged - "
                     f"{', '.join(damaged)} failed the archive's own "
                     f"checksum and was left out; the rest unpacked")
        return destination
    if result.returncode != 0 or not any(destination.iterdir()):
        progress.log(f"  could not unpack {archive.name}: "
                     f"{errors.strip()[:120]}")
        return None
    return destination


#  How 7-Zip names a member that failed its checksum.
DAMAGED_MEMBER = re.compile(r"^ERROR: (?:Data Error|CRC Failed) : (.+)$",
                            re.MULTILINE)


def _damaged_members(errors: str) -> list[str]:
    """The members 7-Zip reported damaged; empty unless every error is one.

    Any other error - a truncated archive, an unknown method - means the
    archive as a whole cannot be trusted, and that is still a failure.
    """
    lines = [line for line in errors.splitlines()
             if line.startswith("ERROR")]
    damaged = DAMAGED_MEMBER.findall("\n".join(lines))
    return [member.strip() for member in damaged] \
        if damaged and len(damaged) == len(lines) else []


def _unpack_inner(package: Package, root: Path, parts: tuple[str, ...],
                  progress: Progress) -> Path | None:
    """Join the parts of an archive inside the archive, and unpack that.

    7-Zip is asked directly, not whichever unpacker ``_extractor`` prefers:
    these are DOS self-extractors, which lha cannot read and 7-Zip opens by
    looking past the program at the front.
    """
    sources = [inside_archive(root, part) for part in parts]
    missing = [part for part, source in zip(parts, sources)
               if not source.is_file()]
    if missing:
        progress.log(f"  {package.label}: {', '.join(missing)} not in the "
                     f"archive")
        return None
    destination = cache_dir() / f"{package.key}-inner.unpacked"
    newest = max(source.stat().st_mtime for source in sources)
    if destination.is_dir() and any(destination.iterdir()) \
            and destination.stat().st_mtime >= newest:
        return destination
    shutil.rmtree(destination, ignore_errors=True)
    destination.mkdir(parents=True)
    joined = cache_dir() / f"{package.key}-inner.bin"
    with open(joined, "wb") as out:
        for source in sources:
            with open(source, "rb") as part:
                shutil.copyfileobj(part, out)
    seven = shutil.which("7z") or shutil.which("7za")
    if seven is None:
        progress.log(f"  {package.label}: 7-Zip is needed to unpack "
                     f"{parts[0]}, and is not installed")
        return None
    result = subprocess.run([seven, "x", "-y", f"-o{destination}", str(joined)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, check=False)
    joined.unlink(missing_ok=True)
    if result.returncode != 0 or not any(destination.iterdir()):
        progress.log(f"  {package.label}: could not unpack {parts[0]}: "
                     f"{result.stderr.decode('utf-8', 'replace').strip()[:120]}")
        shutil.rmtree(destination, ignore_errors=True)
        return None
    return destination


def _stage(package: Package, kind: str, destination: str, name: str,
           data: bytes | Path) -> tuple[str, str]:
    """A file this tool makes, or picks out, for a package - put in the cache
    under ``<key>-<kind>/<destination>`` and paired with where it goes."""
    folder = cache_dir() / f"{package.key}-{kind}" / destination
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if isinstance(data, Path):
        shutil.copy2(data, target)
    else:
        target.write_bytes(data)
    return str(target), destination


def _made(package: Package, root: Path, progress: Progress,
          chosen: Iterable[str] = (),
          settings: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """The files made from the archive's own, for ``Download.made``."""
    out: list[tuple[str, str]] = []
    for item in package.download.made:
        source = inside_archive(root, item.inside)
        try:
            data = (item.make(source, frozenset(chosen), dict(settings or {}))
                    if item.with_settings
                    else item.make(source, frozenset(chosen)))
        except (OSError, ValueError) as error:
            progress.log(f"  {package.label}: {item.destination}/{item.name} "
                         f"not written - {error}")
            continue
        out.append(_stage(package, "made", item.destination, item.name, data))
        progress.log(f"  {package.label}: wrote {item.destination}/{item.name}")
    return out


def chosen_with(keys: Iterable[str], field: str) -> list[Package]:
    """The chosen packages - with what they bring - that set ``field``.

    By what a package says about itself, never by its key.
    """
    return [CATALOGUE_BY_KEY[key] for key in expand(keys)
            if key in CATALOGUE_BY_KEY
            and getattr(CATALOGUE_BY_KEY[key], field)]


def kickstart_tables(package: Package,
                     pairs: Iterable[tuple[str, str]]) -> dict[int, str]:
    """The relocation tables among ``pairs`` that land in ``package``'s
    Kickstart drawer, by the checksum of the ROM each is for."""
    from . import kickstart                                 # noqa: PLC0415
    return kickstart.relocation_tables(
        source for source, destination in pairs
        if destination == package.kickstart_drawer)


#  whdload_tables' answers, by the archives they were read from: the window
#  asks on every change of folder, and the answer only changes with them.
_TABLES_SEEN: dict[tuple, dict[int, str]] = {}


def whdload_tables(progress: Progress | None = None) -> dict[int, str]:
    """The Kickstarts WHDLoad has relocation tables for, by stored checksum.

    The tables are whatever the packages a Kickstart-drawer package needs put
    in that drawer - fetched, or taken from the cache - so the window can say
    which of somebody's ROMs will be used before anything is built.
    """
    progress = progress or Progress()
    out: dict[int, str] = {}
    for package in CATALOGUE:
        if not package.kickstart_drawer:
            continue
        for key in package.requires:
            needed = CATALOGUE_BY_KEY.get(key)
            if needed is None or needed.download is None:
                continue
            archive = download_archive(needed, progress)
            if archive is None:
                continue
            seen = (needed.key, str(archive), archive.stat().st_mtime)
            if seen not in _TABLES_SEEN:
                _TABLES_SEEN[seen] = kickstart_tables(
                    package, fetch(needed, progress))
            out.update(_TABLES_SEEN[seen])
    return out


def scummvm_ini(source: Path, chosen: Iterable[str], drawer: str) -> bytes:
    """ScummVM's own settings, with the chosen games in its launcher.

    A section per game, as Add Game writes one: the target name is the game
    ID, and the path is where the game's package puts it, relative to the
    drawer ScummVM runs from - its ini already points everything at PROGDIR:.
    """
    text = source.read_bytes().decode("latin-1").rstrip("\n") + "\n"
    present = set(re.findall(r"(?m)^\[([^\]]+)\]", text))
    wanted = set(chosen)
    for package in CATALOGUE:                      # the catalogue's order
        game = package.scummvm
        if package.key not in wanted or game is None \
                or game.game in present or not package.download:
            continue
        where = next((d for _i, d in package.download.items
                      if d == drawer or d.startswith(drawer + "/")), None)
        if where is None:
            continue
        relative = where[len(drawer):].strip("/")
        text += (f"\n[{game.game}]\n"
                 f"description={game.description}\n"
                 f"engineid={game.engine}\n"
                 f"gameid={game.game}\n"
                 f"language={game.language}\n"
                 f"platform={game.platform}\n"
                 f"path=PROGDIR:{relative}/\n")
        present.add(game.game)
    return text.encode("latin-1")


def _written(package: Package, progress: Progress,
             chosen: Iterable[str] = (),
             settings: dict[str, str] | None = None,
             picks: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """The files this tool writes itself for a package.

    Any download can have them, not only one laid out drawer by drawer: a
    settings file that says which of a program's optional pieces this machine
    can actually use is exactly that sort of thing.

    ``chosen`` is everything being installed, because some of these files only
    make sense beside something else - a network interface file names a device
    that has to be on the card for the file to describe anything.

    ``settings`` fills ``{placeholder}``s the hardware decides, as it does for
    startup lines; a file with one left unfilled is not written at all, and
    the log says why.
    """
    out: list[tuple[str, str]] = []
    #  A card nobody set a network for is on DHCP.
    values = {**netconf.settings(), **(settings or {})}
    for item in package.download.write:
        if not rule_holds(item.choice, picks):
            continue
        if not item.wanted(chosen, picks):
            progress.log(f"  {package.label}: {item.destination}/{item.name} "
                         f"left out" + (f" - {item.because}" if item.because
                                        else ""))
            continue
        if item.when and not values.get(item.when):
            progress.log(f"  {package.label}: {item.destination}/{item.name} "
                         f"not needed - no {item.when} was set")
            continue
        text = PLACEHOLDER.sub(
            lambda found: values.get(found.group(1), found.group(0)),
            item.text)
        unfilled = PLACEHOLDER.findall(text)
        if unfilled:
            progress.log(f"  {package.label}: {item.destination}/{item.name} "
                         f"left out - it needs to know the "
                         f"{', '.join(unfilled)}, which depends on the "
                         f"Raspberry Pi, and none was chosen")
            continue
        #  Amiga text: Latin-1, as the Amiga reads it.
        out.append(_stage(package, "written", item.destination, item.name,
                          text.encode("latin-1", "replace")))
        progress.log(f"  {package.label}: wrote {item.destination}/{item.name}")
    return out


def _merged(package: Package, root: Path,
            progress: Progress) -> list[tuple[str, str]]:
    """Place an archive laid out like a Workbench disk, drawer by drawer.

    Nothing is dropped silently: whatever is not a system drawer - the docs,
    the publisher's own installer - is staged where the user can find it, and
    said so in the log.
    """
    inner = [p for p in root.iterdir() if p.is_dir()]
    loose = [p for p in root.iterdir()
             if p.is_file() and not p.name.lower().endswith(".info")]
    if len(inner) == 1 and not loose:
        root = inner[0]
    #  A distribution built around an installer keeps the part that is shaped
    #  like a Workbench disk in a drawer of its own; the rest is documentation
    #  and the installer script, which belong on the card only as staging.
    shaped = next((c for c in root.iterdir()
                   if c.is_dir() and c.name.lower() in ("workbench", "amiga")),
                  None)
    known = {name.lower(): name for name in SYSTEM_DRAWERS}
    pairs: list[tuple[str, str]] = []
    staged: list[str] = []
    skip = {s.lower() for s in package.download.skip}
    for entry in sorted((shaped or root).iterdir(), key=lambda e: e.name.lower()):
        target = known.get(entry.name.lower())
        if target and entry.is_dir():
            pairs += _drawer(entry, target, skip)
        elif entry.name.lower().endswith(".info"):
            #  Handled with the file it belongs to, below. A stray icon whose
            #  file is not being placed is left behind deliberately.
            continue
        elif shaped is None:
            staged.append(entry.name)
            pairs.append((str(entry), package.download.stage or STAGING))
    if shaped is not None:
        for entry in sorted(root.iterdir(), key=lambda e: e.name.lower()):
            if entry == shaped or entry.name.lower().endswith(".info"):
                continue
            staged.append(entry.name)
            pairs.append((str(entry), package.download.stage or STAGING))
    #  An icon travels with the file it belongs to.  Every top-level .info was
    #  being dropped here, which cost Roadshow the icon on Install_Roadshow -
    #  and an Installer script with no icon cannot be started from Workbench at
    #  all, so the package arrived staged and unreachable.
    pairs += _icons_for(pairs)
    pairs += _named_icons(package, pairs, progress)
    if staged:
        progress.log(f"  {package.label}: staged {', '.join(staged)}")
    return pairs


def _drawer(drawer: Path, target: str,
            skip: set[str]) -> list[tuple[str, str]]:
    """One drawer of an archive, minus anything it must not place.

    A file the card already keeps its own version of - S:User-Startup above
    all - is never placed whole: the package adds its lines through the
    startup mechanism instead.
    """
    def inside(entry: Path) -> bool:
        name = f"{target}/{entry.name}".lower()
        return name in skip or any(s.startswith(name + "/") for s in skip)

    if not any(inside(entry) for entry in drawer.iterdir()):
        return [(str(drawer), target)]
    out: list[tuple[str, str]] = []
    for entry in sorted(drawer.iterdir()):
        name = f"{target}/{entry.name}".lower()
        if name in skip:
            continue
        if entry.is_dir() and inside(entry):
            out += _drawer(entry, f"{target}/{entry.name}", skip)
        else:
            out.append((str(entry), target))
    return out


def inside_archive(root: Path, named: str) -> Path:
    """Where ``named`` really is, when an archive wraps itself in a drawer.

    Most archives unpack as their own contents; some unpack as a single
    drawer holding them, and that drawer is often named after the release -
    ``Poseidon-6.1-040`` - so writing it into the catalogue would tie the
    entry to one version and one processor and break at the next.

    Only consulted when the path is not there at the top, so an archive that
    happens to have a drawer of the same name at both levels keeps the
    behaviour it always had: this can turn "not in the archive" into a file,
    and can never move one that was already found.
    """
    here = root / named
    if here.exists():
        return here
    drawers = [entry for entry in root.iterdir() if entry.is_dir()]
    if len(drawers) == 1:
        return drawers[0] / named
    return here


def fetch(package: Package, progress: Progress,
          cpu: Cpu | None = None,
          chosen: Iterable[str] = (),
          kernel: str = "",
          settings: dict[str, str] | None = None,
          pi: Pi | None = None,
          choices: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """Download and unpack one package, as (host path, destination) pairs.

    ``choices`` are the answers given to the package's questions; any left
    out take their default.
    """
    picks = picks_for(package, choices)
    if picks:
        progress.log(f"  {package.label}: " + ", ".join(
            f"{key} = {value}" for key, value in picks.items()))
    archive = download_archive(package, progress, cpu, kernel)
    if archive is None:
        return []
    download = package.archive(cpu, kernel)
    root = _placed_as_is(archive) if download.plain \
        else unpack(archive, progress)
    if root is not None and download.inner:
        root = _unpack_inner(package, root, download.inner, progress)
    if root is None:
        return []
    if download.merge:
        return (_merged(package, root, progress)
                + _written(package, progress, chosen, settings, picks)
                + _made(package, root, progress, chosen, settings))
    #  Placed whole - the archive is the program, and goes where `stage` says.
    #  This used to be chosen on `items` alone, so a package that placed its
    #  files by `rename` or wrote its own returned here instead, and its whole
    #  archive went to `stage` - which for such a package is "", the volume
    #  root.
    if not download.places_files:
        inner = [p for p in root.iterdir() if p.is_dir()]
        source = inner[0] if len(inner) == 1 else root
        whole = [(str(source), download.stage)]
        return whole + _named_icons(package, whole, progress)
    out: list[tuple[str, str]] = _written(package, progress, chosen, settings, picks)
    out += _made(package, root, progress, chosen, settings)
    icons = list(download.tooltypes) + [
        (icon.inside, icon.destination, icon.name, icon.tooltypes)
        for icon in download.icons if rule_holds(icon.choice, picks)]
    for inside, destination, newname, entries in icons:
        source = inside_archive(root, inside)
        if not source.exists():
            progress.log(f"  {package.label}: {inside} is not in the archive")
            continue
        try:
            icon = source.read_bytes()
            for entry in entries:
                key, _, value = entry.partition("=")
                icon = amigainfo.set_tooltype(icon, key, value)
        except amigainfo.InfoError as error:
            #  Copied across untouched rather than left out: an icon with no
            #  tool types is what the archive shipped, and the program can
            #  still be pointed at its board by hand.
            progress.log(f"  {package.label}: could not set the tool types on "
                         f"{inside} ({error}); copied as it is")
            icon = source.read_bytes()
        out.append(_stage(package, "tooltypes", destination, newname, icon))
        progress.log(f"  {package.label}: {newname} set to "
                     f"{', '.join(entries)}")
    for inside, destination, newname, tool in download.retool:
        source = inside_archive(root, inside)
        if not source.exists():
            progress.log(f"  {package.label}: {inside} is not in the archive")
            continue
        try:
            icon = amigainfo.set_default_tool(source.read_bytes(), tool)
        except amigainfo.InfoError as error:
            progress.log(f"  {package.label}: {inside} is not an icon this "
                         f"understands ({error}); leaving it out rather than "
                         f"writing one that opens the wrong thing")
            continue
        out.append(_stage(package, "retooled", destination, newname, icon))
        progress.log(f"  {package.label}: {newname} set to open with {tool}")
    for inside, destination, newname in download.rename:
        source = inside_archive(root, inside)
        if not source.exists():
            progress.log(f"  {package.label}: {inside} is not in the archive")
            continue
        out.append(_stage(package, "renamed", destination, newname, source))
        progress.log(f"  {package.label}: {Path(inside).name} installed as "
                     f"{destination}/{newname}")
    chosen = set(chosen)
    placed = (list(download.items)
              + [(inside, destination)
                 for inside, destination, models in download.pi_items
                 if pi in models]
              + [(inside, destination)
                 for inside, destination, needs in download.with_items
                 if needs in chosen])
    absent: set[str] = set()
    for inside, destination in placed:
        path = inside_archive(root, inside)
        if inside.lower().endswith(".info") and inside[:-5] in absent:
            #  An icon for a file that was not unpacked would point at nothing.
            progress.log(f"  {package.label}: {inside} left out with the "
                         f"file it belongs to")
        elif path.exists():
            out.append((str(path), destination))
        else:
            absent.add(inside)
            progress.log(f"  {package.label}: {inside} is not in the archive")
    #  Same rule as for a merged archive: whatever is placed, its icon goes
    #  with it. KingCON listed its Installation script and not
    #  Installation.info, so the script landed with no way to start it.
    out += _icons_for(out)
    out += _named_icons(package, out, progress)
    return out


#  How an Installer icon names the script it runs.  The convention is
#  Commodore's: the icon's DefaultTool is Installer and this tool type says
#  which script to feed it, so the icon need not be named after the script.
SCRIPT_TOOLTYPE = "SCRIPT="

#  An installer lives near the top of an archive; walking a whole Scalos tree
#  to look for one would cost more than it is worth.
ICON_SEARCH_DEPTH = 3


def _named_icons(package: Package, pairs: list[tuple[str, str]],
                 progress: Progress) -> list[tuple[str, str]]:
    """Give a script the icon that names it but is not named after it.

    Several archives ship their installer as a script with no icon of its own,
    beside an icon with no file of its own - ``MCP-Install.english.info`` says
    ``SCRIPT=Install_MCP``, ``Scalos-Install.english.info`` says
    ``SCRIPT=Install.Scalos``, ``Setup.info`` says ``SCRIPT=InstallPicasso96``.

    Workbench shows an icon only when the file beside it exists, so both halves
    are invisible: the script cannot be started and the icon is not drawn.  The
    card then carries a package that says "run its Installer on the Amiga" and
    no way to do it short of a Shell.

    So the icon is placed a second time under the script's name.  The original
    is left where it is - it is what the archive shipped - and nothing is
    invented: these are the archive's own icons, saying themselves which script
    they belong to.
    """
    out: list[tuple[str, str]] = []
    done: set[Path] = set()
    for source, destination in pairs:
        root = Path(source)
        if not root.is_dir():
            continue
        try:
            #  An archive can ship one installer icon per language - MCP has a
            #  deutsch and an english - and they differ only in the LANGUAGE
            #  tool type that Installer reads. Sorted order alone would have
            #  handed a German installer to an English tool, so the language
            #  is chosen rather than fallen into.
            icons = sorted(root.rglob("*.info"),
                           key=lambda i: (0 if "english" in i.name.lower()
                                          else 1, str(i).lower()))
        except OSError:
            continue
        for icon in icons:
            here = icon.relative_to(root).parent
            if len(here.parts) >= ICON_SEARCH_DEPTH:
                continue
            #  An orphan: an icon whose own file is not there.
            if icon.with_name(icon.name[:-len(".info")]).exists():
                continue
            try:
                types = amigainfo.read_tooltypes(icon.read_bytes())
            except Exception:                    # noqa: BLE001 - an odd icon
                continue                         #  is simply not one of these
            named = next((entry[len(SCRIPT_TOOLTYPE):].strip() for entry in types
                          if entry.upper().startswith(SCRIPT_TOOLTYPE)), "")
            if not named:
                continue
            script = icon.parent / named
            if not script.is_file() or script.with_name(
                    script.name + ".info").exists():
                continue
            if script in done:
                continue
            done.add(script)
            where = f"{destination}/{here}".rstrip("/.") if here.parts \
                else destination
            out.append(_stage(package, "iconnames", where, named + ".info",
                              icon))
            progress.log(f"  {package.label}: {named} given the icon from "
                         f"{icon.name}, so it can be started from Workbench")
    return out


def _icons_for(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The icons belonging to what is already being placed.

    On the Amiga a file is only visible in Workbench if its ``.info`` is beside
    it, and a drawer's icon lives in the *parent* of the drawer rather than
    inside it - so the two cases land in different places and both are needed.

    Only icons the archive already carries, and only for things being placed
    anyway: nothing is invented, and an icon whose file was left out stays left
    out.
    """
    already = {(source, destination) for source, destination in pairs}
    placed = {f"{destination}/{Path(source).name}".lower()
              for source, destination in pairs}
    out: list[tuple[str, str]] = []
    for source, destination in pairs:
        path = Path(source)
        if path.name.lower().endswith(".info"):
            continue
        icon = path.with_name(path.name + ".info")
        if not icon.is_file():
            continue
        #  A drawer placed under another name, whose icon is already supplied
        #  under that name, does not also get its own inside it.
        parent, _, leaf = destination.rpartition("/")
        if path.is_dir() and f"{parent}/{leaf}.info".lower() in placed:
            continue
        #  A drawer placed *as* a destination - "AWeb_APL" copied to
        #  "Programs/AWeb_APL" - has its icon one level up, beside the drawer.
        where = (destination.rsplit("/", 1)[0] if path.is_dir()
                 and destination.lower().endswith("/" + path.name.lower())
                 else destination)
        pair = (str(icon), where)
        if pair in already or f"{where}/{icon.name}".lower() in placed:
            continue
        already.add(pair)
        out.append(pair)
    return out


#  Files an archive carries alongside its data but which are not data: an icon
#  is Workbench's business, not the program's, and naming one on a command line
#  would hand a program a file it cannot read.
NOT_DATA = (".info",)


def installed_names(package: Package,
                    pairs: Iterable[tuple[str, str]]) -> list[str]:
    """The data files ``package`` put in the drawer its startup line names.

    Read off the pairs the build resolved, not written down here: the archive
    decides what it ships, and a name typed into the catalogue would be a guess
    that goes wrong the first time its publisher adds or renames one.

    A pair's source is a whole drawer as often as a single file - the archive's
    ``Patterns`` drawer goes to ``Prefs/Presets/Birdie`` entire - so a directory
    is listed rather than named.
    """
    if not package.startup_files:
        return []
    _placeholder, drawer, limit = package.startup_files
    names: list[str] = []
    for source, destination in pairs:
        if destination.replace("\\", "/").lower() != drawer.lower():
            continue
        path = Path(source)
        try:
            found = ([path] if path.is_file()
                     else sorted(c for c in path.iterdir() if c.is_file()))
        except OSError:
            continue
        names += [c.name for c in found
                  if not c.name.lower().endswith(NOT_DATA)]
    names.sort(key=str.lower)
    return names[:limit] if limit else names


def complete_startup(package: Package,
                     pairs: Iterable[tuple[str, str]],
                     settings: dict[str, str] | None = None
                     ) -> list[str] | None:
    """``package``'s startup lines with their placeholders filled in.

    ``None`` when any placeholder cannot be filled, because the lines must
    then not be written at all: Birdie started with no patterns opens its
    about window, which is worse than Birdie not being started, and a
    ``AddUSBHardware`` line missing its unit number is the same shape of
    mistake - a command that runs, succeeds at nothing and says so to nobody.

    ``settings`` carries the values the hardware decides rather than the
    archive: which USB socket the card was built for, and anything of that
    kind added later.
    """
    values = dict(settings or {})
    if package.startup_files:
        placeholder, drawer, _limit = package.startup_files
        names = installed_names(package, pairs)
        if not names:
            return None
        values[placeholder] = " ".join(f'"SYS:{drawer}/{name}"'
                                       for name in names)
    filled: list[str] = []
    for line in package.startup:
        done = PLACEHOLDER.sub(
            lambda found: values.get(found.group(1), found.group(0)), line)
        if PLACEHOLDER.search(done):
            return None
        filled.append(done)
    return filled


#  How an archive marks which processor a binary is for: a suffix on the end
#  of the name, after a dot, an underscore or a hyphen. Matched as a whole
#  suffix so "iGame.030" is one and "AWeb.developer" is not.
CPU_SUFFIX = re.compile(
    r"(?i)^(?P<stem>.+)[._-](?:0[0-9]0|680[0-9]0|88[12]|fpu|nofpu|ppc|mos|os4)$")


def cpu_leftovers(package: Package,
                  pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Builds for other processors, left beside the one that was installed.

    An archive that ships one binary per processor is installed by ``rename``:
    the right one goes on under the name its icon launches. The archive's own
    drawer is usually copied as well, so the others land beside it - and on a
    card built for a 68040 that is ``iGame.030`` and ``iGame.060``, which
    nothing can run, next to ``iGame.040``, which is byte for byte the ``iGame``
    already there.

    Three copies of one program in a drawer, two of them for hardware the
    machine has not got and none of them clickable. Read off the ``rename``
    rather than named here, so it holds for whatever an archive calls them.
    """
    if not package.download or not package.download.rename:
        return {}
    out: dict[str, str] = {}
    for inside, destination, newname in package.download.rename:
        found = CPU_SUFFIX.match(Path(inside).name)
        if not found:
            continue
        stem = found.group("stem").lower()
        #  Everything in the same drawer whose name is that stem with a
        #  processor on the end - the installed one included, because it is
        #  now on the card under the name the icon uses.
        for source, where in pairs:
            here = Path(source)
            names = ([here] if here.is_file()
                     else sorted(here.iterdir()) if here.is_dir() else [])
            for item in names:
                other = CPU_SUFFIX.match(item.name)
                if other is None or other.group("stem").lower() != stem:
                    continue
                landing = f"{where}/{item.name}" if where else item.name
                out[landing] = (f"{newname} is installed as the one this "
                                f"machine runs")
    return out


#  What an icon's DefaultTool says when the file beside it is an Installer
#  script. Both spellings appear in the wild.
RUNS_THE_INSTALLER = ("installer", "c:installer", "sys:c/installer",
                      "sys:system/installer")


def redundant_installers(package: Package,
                         pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """A package's own Installer script, where the build has already installed it.

    An archive ships one so somebody can install it on the Amiga. When this
    tool stages the archive - into ``Storage/Install`` - that script is the
    point of the exercise and must stay. When the tool installs the software
    itself, the script sits in the finished drawer offering to do again what is
    already done: ``Programs/iGame/Install-iGame`` beside the iGame it just
    installed.

    Where it lands is the whole discriminator. Every one of these icons says
    ``DefaultTool=Installer``, staged or not, so the name and the icon cannot
    tell the two cases apart - but a script landing outside the staging drawer
    belongs to software that is already in place.
    """
    out: dict[str, str] = {}
    for source, destination in pairs:
        if destination.replace("\\", "/").lower().startswith(STAGING.lower()):
            continue                     # staged on purpose; the script is why
        here = Path(source)
        try:
            inside = ([here] if here.is_file()
                      else sorted(here.iterdir()) if here.is_dir() else [])
        except OSError:
            continue
        for icon in inside:
            if not icon.name.lower().endswith(".info"):
                continue
            script = icon.with_name(icon.name[:-len(".info")])
            if not script.is_file():
                continue
            try:
                tool = amigainfo.read_default_tool(icon.read_bytes())
            except Exception:            # noqa: BLE001 - not an icon we read
                continue
            if tool.strip().lower() not in RUNS_THE_INSTALLER:
                continue
            why = f"{package.label} is installed already, not staged"
            for name in (script.name, icon.name):
                out[f"{destination}/{name}" if destination else name] = why
    return out


def installs_itself(package: Package) -> bool:
    """Whether the package leaves an installer of its own on the card.

    A whole archive staged in ``Storage/Install`` is one; so is a staged file
    named for installing. The documentation staged beside a package that is
    installed outright does not count.
    """
    download = package.download
    if download is None:
        return False
    staging = STAGING.lower()
    if download.stage.lower().startswith(staging):
        return True
    return any(destination.lower().startswith(staging)
               and "install" in source.rsplit("/", 1)[-1].lower()
               for source, destination in
               ((entry[0], entry[1]) for entry in download.items
                if len(entry) > 1))


#  The Installer options an icon may carry, passed on when it is run for the
#  user rather than started from its icon.
#  LANGUAGE is not among them: an icon made for one language would force it on
#  every card, where Installer's own choice follows the system's.
INSTALLER_TOOLTYPES = ("APPNAME", "MINUSER", "DEFUSER")

#  Words in a script's name that say it is not the one that installs.
NOT_AN_INSTALL = ("uninstall", "deinstall", "remove", "backup", "restore",
                  "delete", "clean", "update", "upgrade")
#  Languages an archive offers its installer in besides English.
OTHER_LANGUAGES = ("deutsch", "german", "francais", "french", "italiano",
                   "italian", "espanol", "spanish", "svenska", "swedish",
                   "dansk", "danish", "norsk", "nederlands", "dutch",
                   "polski", "polish", "suomi", "finnish", "cesky", "czech",
                   "portugues", "russian", "magyar", "hungarian")


def _installer_rank(installer: "StagedInstaller", language: str) -> tuple:
    """Lower is better: which of a package's installers is the one to run."""
    name = installer.script.lower()
    words = f"{installer.drawer} {name}".lower()
    return (any(word in name for word in NOT_AN_INSTALL),
            "install" not in name,
            language not in ("", "english") or any(
                word in words for word in OTHER_LANGUAGES),
            installer.drawer.count("/"), len(name))


@dataclasses.dataclass(frozen=True)
class StagedInstaller:
    """An installer script left on the card, and how its icon would run it."""
    package: str                     # catalogue key
    drawer: str                      # on the card, below the drive's root
    script: str                      # file name inside ``drawer``
    options: tuple[tuple[str, str], ...] = ()


def staged_installers(credit: dict[tuple[str, str], str]
                      ) -> list[StagedInstaller]:
    """The installers the build leaves in ``Storage/Install``, in order.

    ``credit`` is the build's map from each (source, destination) pair to the
    package that asked for it. An installer is what its archive says is one:
    an icon whose default tool is Installer, naming its script either by its
    own name or by a ``SCRIPT=`` tool type. Only one is taken from each
    package, the one that installs; none if all of them remove or back up.
    Nothing about a package is
    written down here, so a new one with an installer is found as it is.
    """
    found: list[tuple[StagedInstaller, str]] = []
    seen: set[tuple[str, str]] = set()
    staging = STAGING.lower()
    for (source, destination), key in credit.items():
        here = destination.replace("\\", "/").strip("/")
        if not here.lower().startswith(staging):
            continue
        root = Path(source)
        try:
            if root.is_dir():
                icons = [(icon, f"{here}/{icon.parent.relative_to(root)}"
                          .rstrip("/."), icon.parent)
                         for icon in sorted(root.rglob("*.info"))
                         if len(icon.relative_to(root).parent.parts)
                         < ICON_SEARCH_DEPTH]
            elif root.name.lower().endswith(".info") and root.is_file():
                icons = [(root, here, root.parent)]
            else:
                continue
        except OSError:
            continue
        for icon, drawer, beside in icons:
            try:
                data = icon.read_bytes()
                tool = amigainfo.read_default_tool(data)
                types = amigainfo.read_tooltypes(data)
            except Exception:                    # noqa: BLE001 - not an icon
                continue
            if tool.strip().lower() not in RUNS_THE_INSTALLER:
                continue
            named = next((entry[len(SCRIPT_TOOLTYPE):].strip()
                          for entry in types
                          if entry.upper().startswith(SCRIPT_TOOLTYPE)), "")
            script = named or icon.name[:-len(".info")]
            #  A script is placed by its own pair when its icon is a file of
            #  its own; one picked out for another script is looked for beside
            #  the icon it was taken from.
            if not (beside / script).is_file() \
                    and (root.is_dir() or not named):
                continue
            if (drawer, script) in seen:
                continue
            seen.add((drawer, script))
            options = tuple(
                (name, entry.partition("=")[2].strip())
                for entry in types for name in INSTALLER_TOOLTYPES
                if entry.upper().startswith(name + "=")
                and entry.partition("=")[2].strip())
            language = next((entry.partition("=")[2].strip().lower()
                             for entry in types
                             if entry.upper().startswith("LANGUAGE=")), "")
            found.append((StagedInstaller(key, drawer, script, options),
                          language))
    #  One installer to a package: its archive may carry an uninstaller, a
    #  backup of its settings and a copy for each language as well.
    best: dict[str, tuple[tuple, StagedInstaller]] = {}
    for installer, language in found:
        rank = _installer_rank(installer, language)
        if installer.package not in best or rank < best[installer.package][0]:
            best[installer.package] = (rank, installer)
    out = [installer for installer, _language in found
           if best[installer.package][1] is installer
           and not best[installer.package][0][0]]
    return out


# -------------------------------------------------------------- choosing

def suits(key: str, chipset: Chipset, display: Display, **hardware) -> bool:
    package = CATALOGUE_BY_KEY.get(key)
    return package is not None and package.suits(chipset, display, **hardware)




def principal_programs(keys: list[str], progress: Progress | None = None,
                       **kw) -> tuple[dict[str, tuple[str, str, tuple | None]],
                                      set[str]]:
    """What the chosen packages install, by program name, and where they go.

    Nothing is written down in the catalogue: the names come from the
    archives themselves, so a duplicate can be looked for on any drive
    rather than only on the one distribution somebody checked by hand.

    Only *principal* programs - what a package puts at the top of a drawer,
    and only real AmigaDOS executables. A file buried three levels inside a
    package's tree is support, and its name is not the program's: matching on
    those turned a PFS3 tool into a duplicate of something inside Visage.
    """
    from . import content                                   # noqa: PLC0415
    wanted: dict[str, tuple[str, str, tuple | None]] = {}
    filling: set[str] = set()
    for key in expand(keys):
        package = CATALOGUE_BY_KEY.get(key)
        if package is None or package.download is None:
            continue
        for source, destination in overlays_for([key], progress=progress, **kw):
            path = Path(source)
            #  Only a *drawer* going onto the card fills its destination. A
            #  single file landing in one does not, and treating it that way
            #  put bare top-level drawers into this set - Programs, Utilities,
            #  Audio, System, Prefs, Storage, Libs, C, S, L, Devs, Locale and
            #  WBStartup, every one of them from some package dropping an icon
            #  beside its drawer. find_duplicates skips anything inside a
            #  drawer this build fills, so that suppressed duplicate detection
            #  almost everywhere a program lives: of a full package selection
            #  on ClassicWB only Tools/SysInfo was ever reported, and only
            #  because no package happens to put a file in Tools.
            if path.is_dir():
                filling.add(destination)
            try:
                candidates = ([path] if path.is_file()
                              else [c for c in path.iterdir() if c.is_file()])
            except OSError:
                continue
            for item in candidates:
                if not item.name:
                    continue
                try:
                    with open(item, "rb") as handle:
                        if handle.read(4) != HUNK_HEADER:
                            continue
                        data = HUNK_HEADER + handle.read()
                except OSError:
                    continue
                wanted.setdefault(item.name.lower(),
                                  (key, package.label,
                                   content.version_of(data)))
    return wanted, filling


def overlays_for(keys: list[str],
                 rtg: bool = True,
                 chipset: Chipset = Chipset.AGA,
                 display: Display | None = None,
                 progress: Progress | None = None,
                 allow_download: bool = True) -> list[tuple[str, str]]:
    """The pairs alone, for callers that do not care which package gave them."""
    return [pair for _key, pairs in overlays_by_package(
        keys, rtg, chipset, display, progress, allow_download)
        for pair in pairs]


def overlays_by_package(keys: list[str],
                        rtg: bool = True,
                        chipset: Chipset = Chipset.AGA,
                        display: Display | None = None,
                        progress: Progress | None = None,
                        allow_download: bool = True,
                        pi: Pi | None = None,
                        cpu: Cpu | None = None,
                        emu68_tag: str | None = None,
                        kernel: str = "",
                        machine: Machine | None = None,
                        insisted: Iterable[str] = (),
                        release: tuple[int, ...] | None = None,
                        emu68: bool | None = None,
                        own_installers: bool = False,
                        network: dict[str, str] | None = None,
                        choices: dict[str, dict[str, str]] | None = None
                        ) -> list[tuple[str, list[tuple[str, str]]]]:
    """Turn chosen packages into (source, destination) pairs to copy.

    Everything comes from its publisher - Aminet, or the project that makes
    it. Software used to be able to come out of a donor system instead, which
    meant a card was built from whatever some other installation happened to
    hold, at whatever age; every package here now names where it comes from.
    """
    if display is None:
        display = Display.RTG_HDMI if rtg else Display.NATIVE
    progress = progress or Progress()
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(pairs: list[tuple[str, str]]) -> None:
        for pair in pairs:
            #  Several packages lean on the same library - three of them want
            #  codesets - and copying one file twice is not merely wasteful:
            #  the writer creates files and refuses to overwrite, so the
            #  second copy would end the build.
            if pair not in seen:
                seen.add(pair)
                out.append(pair)

    by_package: list[tuple[str, list[tuple[str, str]]]] = []
    wanted = expand(keys, release)
    #  Installed although they do not suit: the user was told why and chose
    #  them anyway - and so is what each needs, which came with the choice.
    overruled = set(expand(list(insisted)))
    #  Once for the card, not per package: it reads the host's time zone.
    settings = {**hardware_settings(pi), **(network or {})}
    for key in wanted:
        package = CATALOGUE_BY_KEY.get(key)
        if package is None or (key not in overruled and not package.suits(
                chipset, display, pi=pi, cpu=cpu, emu68_tag=emu68_tag,
                machine=machine, emu68=emu68)):
            continue
        if not allow_download or package.download is None:
            continue
        if own_installers:
            package = for_own_installer(package)
        fetched = fetch(package, progress, cpu, wanted, kernel, settings, pi,
                        (choices or {}).get(key))
        if not fetched:
            progress.log(f"  WARNING: {package.label} could not be fetched "
                         f"from {package.download.where}, so it is not on "
                         f"this card")
            #  Where something else does the same job and *can* be fetched,
            #  say so. A card with no TCP/IP stack is a card where none of
            #  the networking software works, and being told that the one
            #  thing standing in the way is a download somebody else's
            #  publisher will not serve is only half the news. Found by the
            #  job the package does rather than by naming it, so it holds for
            #  whatever pair of alternatives the catalogue grows next.
            instead = [other.label for other in CATALOGUE
                       if other.role and other.role == package.role
                       and other.key != package.key
                       and other.download is not None
                       and not other.download.manual
                       and other.suits(chipset, display, pi=pi, cpu=cpu,
                                       emu68_tag=emu68_tag, machine=machine,
                                       emu68=emu68)]
            if instead:
                progress.log(f"  {' or '.join(instead)} does the same job and "
                             f"can be downloaded; tick it on the Packages "
                             f"page instead")
        before = len(out)
        add(fetched)
        #  Only what this package actually contributed: a library two of them
        #  want belongs to whichever asked first, and listing it twice would
        #  say the card has two of it.
        if len(out) > before:
            by_package.append((key, out[before:]))
    return by_package


def to_get_online(machine: Machine, display: Display, *,
                  pi: Pi | None = None, cpu: Cpu | None = None,
                  emu68_tag: str | None = None,
                  emu68: bool | None = None) -> list[str]:
    """What a ready-made system needs added to reach a network on a PiStorm.

    A TCP/IP stack that can be fetched - the recommended one, or another
    doing the same job where that one is a manual download - and the Pi's
    own network interfaces.  Everything else a system brings for itself:
    PiMiga has its browsers, and its own stack was set up for an emulator.
    """
    def fits(package: Package) -> bool:
        return package.suits(machine.chipset, display, pi=pi, cpu=cpu,
                             emu68_tag=emu68_tag, machine=machine,
                             emu68=emu68)

    stacks = sorted((p for p in CATALOGUE
                     if p.role == ROLE_TCP_IP_STACK and fits(p)
                     and p.download is not None and not p.download.manual),
                    key=lambda p: not p.default)
    interfaces = [p for p in CATALOGUE
                  if p.download is not None and fits(p)
                  and any(item.destination.startswith(NET_INTERFACES)
                          for item in p.download.write)]
    return [p.key for p in stacks[:1] + interfaces]


def suggested(machine: Machine, display: Display, *,
              networking: bool = False, pi: Pi | None = None,
              cpu: Cpu | None = None, emu68_tag: str | None = None,
              release: tuple[int, ...] | None = None,
              emu68: bool | None = None) -> list[str]:
    """A sensible set for this machine and this screen.

    Nothing is listed here.  Every package says for itself whether it is
    recommended (``default``) and what it needs to be worth having
    (``rtg_only``, ``native_only``, ``chipsets``, ``or_rtg``), and this walks
    the catalogue applying those.  Adding a package to the recommended set is
    then one word on the package, and it cannot fall out of step with the tick
    boxes on the packages page, which read the same field.

    That mattered.  This used to be a hand-written list of keys, and it had
    drifted from the ``default`` flags in both directions: DefIcons and
    FreeWheel were ticked on a fresh window but never suggested, while iGame,
    the icon library, MagicMenu, VisualPrefs, FBlit, FText, FullPalette,
    Picasso96 and Scalos were suggested but never ticked.  Two answers to
    "what should this card carry?", disagreeing about nine packages.

    The reasoning behind the flags, which is the part worth writing down:

    * The CPU patches are deliberately NOT recommended.  Newer SetPatch and
      CPU libraries look like an obvious win on a 68040-class machine, and
      they stop every WHDLoad game from running - which is what these cards
      are mostly for.
    * On a native screen the cost is the chipset drawing it, so FBlit, FText
      and a locked palette earn their place - and none of them mean anything
      on a bare Pi with no Amiga chipset to patch, which is why they name the
      chipsets they want rather than being special-cased here.
    * On an RTG screen there is no blitter in the way; Picasso96 is the point
      of it, and a heavier desktop becomes affordable.
    * Networking is off unless it was asked for, so nothing in the network
      category is recommended until there is a network to use.  The extras in
      it - an FTP client, an IRC client - stay off even then: they are a
      preference, not part of getting online.
    """
    picked = [p.key for p in CATALOGUE
            if p.default
            and not p.support_only              # arrives via ``requires``
            and (networking or p.category is not Category.NETWORK)
            and p.suits(machine.chipset, display, pi=pi, cpu=cpu,
                        emu68_tag=emu68_tag, machine=machine, emu68=emu68)
            #  Nor anything advised against on the AmigaOS being installed:
            #  a suggestion is not the place to overrule the advice.
            and not p.os_reasons(release)]
    #  A package that can only be downloaded by hand is no use in a set the
    #  card is built from: where another one with the same job can be
    #  fetched, that one is suggested, as it is for getting online.
    online = to_get_online(machine, display, pi=pi, cpu=cpu,
                           emu68_tag=emu68_tag, emu68=emu68) \
        if networking else []
    for key in list(picked):
        package = CATALOGUE_BY_KEY[key]
        if package.download is None or not package.download.manual \
                or not package.role:
            continue
        instead = [k for k in online
                   if CATALOGUE_BY_KEY[k].role == package.role]
        if instead:
            picked.remove(key)
            picked += [k for k in instead if k not in picked]
    picked += [k for k in online if k not in picked]
    #  Nor two that clash: what the display holds on to (Picasso96 on an RTG
    #  screen) stays, then the first in the catalogue, and anything
    #  clashing with what is already in the set - or with what it brings -
    #  is left for the user to choose, and be told about.
    out: list[str] = []
    for key in held_first(picked, machine.chipset, display):
        #  What a package needs a job done for is met by the set's own
        #  package for it, not by the recommended one.
        #  Nor what it brings in with it: FText brings FBlit, which a
        #  Picasso96 already in the set rules out.
        held = expand(out, have=picked)
        if not any(CATALOGUE_BY_KEY[k].clash_reasons(held)
                   for k in expand([key], have=picked)):
            out.append(key)
    return out
