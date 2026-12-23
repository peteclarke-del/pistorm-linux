"""Quick setup: a sensible card built from whatever material is to hand.

The layout chosen here is the one that suits a PiStorm card rather than the one
that suits a 1994 hard drive:

* a **small FFS system partition**, because Kickstart provides FFS with no
  driver, so DH0 mounts on a bare machine no matter what else goes wrong - but
  FFS is slow and needs a full validation pass after an unclean shutdown, so it
  is kept to about a gigabyte;
* a **PFS3 work partition** taking the rest of the card, because SD cards are
  large and FFS on tens of gigabytes is a bad idea.

PFS3 is not in ROM, so its handler has to be embedded in the RDB; the tool can
lift one out of any image that already has it.  We cannot *format* PFS3, so the
work partition is created and formatted on the Amiga.
"""
from __future__ import annotations

import dataclasses
import functools
import re
import subprocess
import time
from pathlib import Path

from . import amigaos, builder, emu68, kickstart, machines, packages, rdb
from .util import GIB, HUNK_HEADER, MIB, human_size

DEFAULT_BOOT_SIZE = 256 * MIB
DEFAULT_SYSTEM_SIZE = 1 * GIB
MIN_SYSTEM_SIZE = 64 * MIB


@dataclasses.dataclass
class Detected:
    """What we could find without asking the user anything."""

    kickstart: kickstart.RomInfo | None = None
    kickstart_folder: str = ""
    adf_folder: str = ""
    adf_version: str = ""
    adf_complete: bool = False
    adf_summary: str = ""
    pfs3_donor: str = ""
    #  A folder of known-good files used to stand in for anything that cannot
    #  be read from a source drive.
    spare_folder: str = ""
    #  Where the PFS3 handler came from, for the interface to explain itself.
    pfs3_source: str = ""

    @property
    def can_install_os(self) -> bool:
        return bool(self.adf_folder) and self.adf_complete


def _search_roots(extra: list[str] | None = None) -> list[Path]:
    here = Path(__file__).resolve().parent.parent.parent
    #  Deliberately not ~/Downloads: scanning it means opening every .adf in a
    #  potentially enormous folder before the window is even usable.
    roots = [here / "samples", Path.home() / "Amiga"]
    roots += [Path(p) for p in (extra or [])]
    return [r for r in roots if r.is_dir()]


#  Names the PFS3 handler goes by.  The "aio" build is the all-in-one one that
#  serves both the PFS3 and PDS3 DosTypes.
PFS3_HANDLER_NAMES = ["pfs3aio", "pfs3", "pfs3aio020-60", "pfs3ds"]


def _read_handler(path: Path, attempts: int = 3) -> bytes | None:
    """Read a candidate handler, retrying transient errors.

    Sources are often loop-mounted disk images, which do throw the occasional
    ``Errno 5``.  Treating that as "no handler here" once cost a silent failure
    to find a perfectly good file.
    """
    for attempt in range(attempts):
        try:
            data = path.read_bytes()
            return data if data[:4] == HUNK_HEADER else None
        except OSError:
            if attempt + 1 < attempts:
                time.sleep(0.25 * (attempt + 1))
    return None


def cached_pfs3_handler() -> Path | None:
    cache = emu68.cache_dir() / "pfs3aio"
    return cache if cache.is_file() and cache.stat().st_size > 0 else None


#  Toni Wilen's PFS3 All-In-One, fetched from Aminet when a card needs a PFS3
#  handler and none can be found.  Not part of the package catalogue: it is
#  embedded in the RDB, not copied onto a drive.
PFS3AIO_PACKAGE = packages.Package(
    "pfs3aio", "PFS3 handler", "PFS3 All-In-One file system handler.",
    download=packages.Download("disk/misc/pfs3aio.lha"))


def fetch_pfs3_handler(progress) -> Path:
    """Download pfs3aio from Aminet, check it, cache it and return the path.

    Raises RuntimeError when the file cannot be had or is not a handler.
    """
    advice = ("Point to a pfs3aio file, or choose FFS-INTL for the drives.")
    archive = packages.download_archive(PFS3AIO_PACKAGE, progress)
    root = packages.unpack(archive, progress) if archive else None
    found = root / "pfs3aio" if root else None
    if found is None or not found.is_file():
        found = next((p for p in root.rglob("pfs3aio") if p.is_file()), None) \
            if root else None
    if found is None:
        raise RuntimeError(f"pfs3aio could not be fetched from Aminet "
                           f"(disk/misc/pfs3aio.lha). {advice}")
    data = _read_handler(found)
    version = builder.handler_version(data) if data else 0
    if not version:
        raise RuntimeError(f"The pfs3aio file fetched from Aminet is not a "
                           f"usable handler. {advice}")
    path = _cache_handler(data)
    progress.log(f"PFS3 handler: pfs3aio {version >> 16}.{version & 0xFFFF} "
                 f"fetched from Aminet")
    return path


def pfs3_missing() -> str:
    """What happens to a card whose PFS3 drives have no handler found."""
    if builder.pfs3_fetch_possible():
        return "none found; pfs3aio is fetched from Aminet when the card is built"
    return ("none found, and pfs3aio cannot be fetched from Aminet without "
            "7z or lha installed")


def find_pfs3_handler(extra_folders: list[str] | None = None) -> tuple[Path, str] | None:
    """Locate a PFS3 handler, returning (path, where it came from).

    PFS3 partitions can now be *created* here, but AmigaOS still cannot *mount*
    one without the handler: it is not in Kickstart, so a copy has to be
    embedded in the RDB.  Rather than asking every time, look for one and keep
    it: an emulator installation usually has ``L:pfs3aio``, and any image with
    PFS3 partitions carries the handler inside its own RDB.
    """
    cached = cached_pfs3_handler()
    if cached is not None:
        return cached, "cached from an earlier build"

    roots = _search_roots(extra_folders)
    #  A plain handler file, which is what an emulator's L: drawer holds - and
    #  what this project keeps in samples/ so a build never has to go looking.
    for root in roots:
        for name in PFS3_HANDLER_NAMES:
            for candidate in list(root.rglob(name))[:4]:
                if not candidate.is_file():
                    continue
                data = _read_handler(candidate)
                if data is not None:
                    return _cache_handler(data), str(candidate)

    #  Otherwise lift one out of the RDB of any hard disk image lying about.
    from . import builder as builder_module
    for root in roots:
        for pattern in ("*.hdf", "*.img"):
            for candidate in list(root.rglob(pattern))[:6]:
                try:
                    with open(candidate, "rb") as handle:
                        located = builder_module.find_rdb(handle)
                except OSError:
                    continue
                if located is None:
                    continue
                for filesystem in located[1].filesystems:
                    if filesystem.seglist:
                        return (_cache_handler(filesystem.seglist),
                                f"{candidate.name} (from its RDB)")
    return None


#  What an IDE driver that reaches past 4 GB says it is: the A600's and
#  A1200's scsi.device names itself IDE_scsidisk, and Kickstart 3.1.4 (V45 of
#  the driver) is where it learned TD64 and NSD.  Proved with 3.2's 47.4.
IDE_DRIVER_NAME = "scsi.device"
IDE_DRIVER_ID = re.compile(rb"IDE_scsidisk (\d+)\.(\d+)")
IDE_DRIVER_FIRST_LARGE = 45
#  The models a driver can be for: the machines with an IDE port, by the
#  name AmigaOS and LoadModule give them.
IDE_MODELS = frozenset(machine.amiga_model for machine in machines.MACHINES
                       if machine.ide_port)


def ide_driver_version(data: bytes) -> tuple[int, int] | None:
    """The version an IDE scsi.device reports, or None if it is not one."""
    if data[:4] != HUNK_HEADER:
        return None
    found = IDE_DRIVER_ID.search(data)
    return (int(found.group(1)), int(found.group(2))) if found else None


def _driver_cache() -> Path:
    return emu68.cache_dir() / "drivers"


def find_ide_drivers(extra_folders: list[str] | None = None
                     ) -> dict[str, Path]:
    """The IDE drivers that reach past 4 GB, by the model each is for.

    Found in a drawer named for its model - ``drivers/A1200/scsi.device`` -
    which is how LoadModule lays them out and the only way a file can say
    which machine it suits.  Anything found is kept in the cache, so the
    installed application finds it again without the samples folder.
    """
    cache = _driver_cache()
    found = {path.parent.name: path
             for path in cache.glob(f"*/{IDE_DRIVER_NAME}") if path.is_file()}
    if found:
        return found
    for root in _search_roots(extra_folders):
        for candidate in root.rglob(IDE_DRIVER_NAME):
            model = candidate.parent.name
            if model not in IDE_MODELS or model in found:
                continue
            try:
                data = candidate.read_bytes()
            except OSError:
                continue
            version = ide_driver_version(data)
            if version is None or version[0] < IDE_DRIVER_FIRST_LARGE:
                continue
            kept = cache / model / IDE_DRIVER_NAME
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_bytes(data)
            found[model] = kept
    return found


def _cache_handler(data: bytes) -> Path:
    cache = emu68.cache_dir() / "pfs3aio"
    cache.write_bytes(data)
    return cache


def detect(extra_folders: list[str] | None = None) -> Detected:
    """Look in the obvious places for a Kickstart, Workbench disks and a donor."""
    found = Detected()
    for root in _search_roots(extra_folders):
        if not found.spare_folder:
            found.spare_folder = str(root)
        if found.kickstart is None:
            roms = [r for r in kickstart.scan(root) if r.usable]
            best = best_rom(roms)
            if best is not None:
                found.kickstart = best
                found.kickstart_folder = str(best.path.parent)
        if not found.adf_folder:
            disks = amigaos.scan(root)
            if disks:
                chosen = amigaos.choose_set(disks)
                missing = amigaos.missing_roles(chosen)
                #  Record the folder that actually holds the disks.
                folder = next(iter(chosen.values())).path.parent
                found.adf_folder = str(folder)
                found.adf_version = next(iter(chosen.values())).version
                found.adf_complete = not missing
                names = ", ".join(sorted(m.role.label for m in chosen.values()))
                found.adf_summary = (
                    f"{names}" if not missing
                    else f"{names} (missing "
                         f"{', '.join(r.label for r in missing)})")
    handler = find_pfs3_handler(extra_folders)
    if handler is not None:
        found.pfs3_donor, found.pfs3_source = str(handler[0]), handler[1]
    return found


def best_rom(roms: list[kickstart.RomInfo],
             os_version: str = "") -> kickstart.RomInfo | None:
    """Pick the Kickstart that best suits an Emu68 card.

    Emu68 wants an A1200/AGA ROM.  Where the AmigaOS release being installed is
    known, a matching Kickstart is preferred - Workbench 3.1 belongs with
    Kickstart 3.1, not with 3.2.
    """
    #  AmigaOS 3.5 and 3.9 are the strict ones: they need Kickstart 3.1 and
    #  will not run on 3.2, so a 47.x ROM is not merely a worse answer for
    #  them but a refusal. Without a release to go on the last tiebreak below
    #  prefers the *highest* version, which picks exactly the ROM they cannot
    #  use - so saying which release this is for matters here.
    wanted = {"3.1": (40, 68), "3.0": (39, 106), "3.2": (47, 96),
              "3.5": (40, 68), "3.9": (40, 68)}.get(os_version)

    def score(rom: kickstart.RomInfo) -> tuple:
        return (
            1 if rom.usable else 0,
            _aga_rank(rom),
            2 if wanted and (rom.version, rom.revision) == wanted else 0,
            1 if (rom.version, rom.revision) in kickstart.KNOWN_ROMS else 0,
            #  Prefer the plain A1200 build over A4000/A3000 dumps of the same
            #  revision, and a 3.1 ROM over an older one.
            1 if "a1200" in rom.path.name.lower().replace(" ", "") else 0,
            rom.version or 0, rom.revision or 0,
        )

    usable = [r for r in roms if r.usable]
    return max(usable, key=score) if usable else None


def quick_config(target: str, target_is_device: bool, card_size: int,
                 detected: Detected, *, board: str = "pistorm32lite",
                 system_size: int = DEFAULT_SYSTEM_SIZE,
                 boot_size: int = DEFAULT_BOOT_SIZE,
                 install_os: bool = True,
                 work_partition: bool = True) -> builder.BuildConfig:
    """Turn the detected material into a ready-to-run build."""
    #  On a small card the default boot partition would swallow everything, so
    #  shrink it rather than refusing; 64 MiB still holds Emu68 and a Kickstart.
    if card_size < boot_size * 3:
        boot_size = max(64 * MIB, min(boot_size, card_size // 4))
    usable = card_size - boot_size - 8 * MIB
    if usable <= MIN_SYSTEM_SIZE:
        raise ValueError(
            f"A {human_size(card_size)} card is too small for a PiStorm setup: "
            f"it needs room for a {human_size(boot_size)} boot partition and an "
            f"Amiga drive.")
    system_size = max(MIN_SYSTEM_SIZE, min(system_size, usable))

    partitions = []
    if work_partition and usable - system_size > 64 * MIB:
        partitions.append(builder.AmigaPartitionSpec(
            "DH0", system_size, "FFS-INTL", bootable=True, boot_priority=0))
        partitions.append(builder.AmigaPartitionSpec(
            "DH1", None, "PFS3", bootable=False, boot_priority=-128))
    else:
        #  Too small to be worth splitting: one FFS system drive.
        partitions.append(builder.AmigaPartitionSpec(
            "DH0", None, "FFS-INTL", bootable=True, boot_priority=0))

    wants_os = install_os and detected.can_install_os
    return builder.BuildConfig(
        mode=builder.BuildMode.FRESH,
        target=target,
        target_is_device=target_is_device,
        image_size=card_size,
        variant=board,
        boot_size=boot_size,
        amiga_partitions=partitions,
        kickstart_path=str(detected.kickstart.path) if detected.kickstart else "",
        pfs3_binary=detected.pfs3_donor,
        install_amigaos=wants_os,
        spare_files_folder=detected.spare_folder,
        adf_folder=detected.adf_folder if wants_os else "",
        adf_version=detected.adf_version if wants_os else "",
        amiga_volume_name="Workbench",
    )


def _describe_imported_drive(path: str) -> tuple[list[str], bool]:
    """The drives inside an .hdf the card is being built around.

    What goes on the card is the image's own layout, so that is what has to
    be shown - reading the partition list instead announced an empty DH0 on a
    card whose whole point was the drive in this file.
    """
    try:
        info = builder.inspect_hdf(path)
    except Exception as error:                   # noqa: BLE001 - report it
        return [f"Amiga drive: {Path(path).name} - cannot be read: {error}"], False
    lines = [f"Amiga drive: {info.description}"]
    pfs3 = False
    if info.table is not None:
        for partition in info.table.partitions:
            size = human_size(partition.size_bytes(info.table.geometry))
            boot = ", bootable" if partition.bootable else ""
            name = rdb.dostype_name(partition.dostype)
            pfs3 |= name.startswith(("PFS", "PDS"))
            lines.append(f"{partition.drive_name}: {size}, {name}{boot} - "
                         f"copied from {Path(path).name}")
    else:
        name = (rdb.dostype_name(info.bare_dostype)
                if info.bare_dostype is not None else "the file system in it")
        pfs3 = name.startswith(("PFS", "PDS"))
        lines.append(f"DH0: {human_size(info.size)}, {name} - the whole of "
                     f"{Path(path).name}, with an RDB built around it")
    return lines, pfs3


def describe(config: builder.BuildConfig, detected: Detected) -> str:
    """A plain account of what the build will actually put on the card."""
    if config.mode is builder.BuildMode.REWRITE:
        return _describe_rebuild(config)
    if config.drives_target:
        #  Two things are written, and each is described as what it is.
        boot = describe(config.boot_card_part(), detected)
        #  Emu68's options go in the boot card's cmdline.txt, so they are
        #  said there rather than after the drives.
        cmdline = config.boot_options.cmdline()
        if cmdline:
            boot += f"\nEmu68 options: {cmdline}"
        drives = describe(config.drives_part(), detected)
        return (f"The Pi's boot card ({config.target or 'not chosen yet'}):\n"
                f"{boot}\n\nThe Amiga drives ({config.drives_target}):\n"
                f"{drives}")
    if config.amiga_only:
        #  No boot partition and no MBR: the card is Amiga drives and nothing
        #  else, which is what a real accelerator's IDE controller reads.
        lines = ["No boot partition: the Rigid Disk Block starts at block 0, "
                 "for an Amiga IDE or SCSI controller rather than Emu68"]
    else:
        carries = "FAT32 with Emu68" if config.install_emu68 else \
            "FAT32, without Emu68 - only what is put on it below"
        lines = [f"Boot partition: {human_size(config.boot_size)} {carries}"]
    if config.amiga_only:
        pass                    # nothing here maps a ROM; the machine has its own
    elif config.kickstart_path:
        name = detected.kickstart.name if detected.kickstart else "Kickstart"
        lines.append(f"Kickstart: {name}")
    elif config.install_emu68:
        lines.append("Kickstart: none chosen - Emu68 will use the ROM chip "
                     "in the Amiga")
    else:
        #  Emu68 is not being installed, but the boot partition is still
        #  written and whatever Emu68 is already on the card will look for a
        #  ROM there. So this is a note about what is not being replaced,
        #  not a claim that nothing needs one.
        lines.append("Kickstart: none being written - whatever is already on "
                     "the card's boot partition is left alone")

    #  Two of the three tasks do not use the partition list at all: the drive
    #  comes out of the image, with its own layout. Walking the list anyway
    #  described a card that was never going to be built, and described its
    #  boot drive as empty - which is the opposite of what happens.
    if config.mode is builder.BuildMode.HDF and config.hdf_image:
        described, pfs3 = _describe_imported_drive(config.hdf_image)
        lines.extend(described)
        #  The RDB is the image's, but the handler still has to be in it or
        #  nothing mounts, and the repair pass puts one there.
        if pfs3 and not config.pfs3_binary:
            lines.append(f"PFS3 handler: {pfs3_missing()}")
        elif pfs3:
            lines.append(f"PFS3 handler: found "
                         f"({Path(config.pfs3_binary).name})")
        return "\n".join(lines)
    if config.mode is builder.BuildMode.IMAGE and config.source_image:
        lines = [f"Writing {Path(config.source_image).name} to the card as it "
                 f"is, with its own partitions and everything on them"]
        if config.patch_display:
            lines.append("The saved screen mode will be adapted afterwards")
        return "\n".join(lines)

    filled_system = False
    for spec in config.amiga_partitions:
        size = "the rest of the card" if spec.size is None else human_size(spec.size)
        label = spec.volume_name or spec.name
        shown = spec.name if label == spec.name else f"{spec.name} ({label}:)"
        #  Say what will be *in* it, rather than assuming it needs formatting.
        if spec.content_folder:
            content = f"copied from {Path(spec.content_folder).name}"
            filled_system |= spec.bootable
        elif spec.content_hdf:
            where = (f" partition {spec.content_hdf_partition}"
                     if spec.content_hdf_partition else "")
            content = f"copied from {Path(spec.content_hdf).name}{where}"
            filled_system |= spec.bootable
        elif spec.bootable and config.os_cd:
            content = (f"AmigaOS installed from "
                       f"{Path(config.os_cd).name}")
            filled_system = True
        elif spec.bootable and config.install_amigaos:
            content = (f"AmigaOS {config.adf_version} installed from your "
                       f"floppy images")
            filled_system = True
        else:
            content = "left empty - format it on the Amiga"
        lines.append(f"{shown}: {size}, {spec.dostype} - {content}")

    #  Only of a card that has Amiga drives: the Pi's boot card in a split
    #  build has none, and was told to format its boot drive in HDToolBox.
    if not filled_system and config.amiga_partitions:
        lines.append("Nothing will be installed onto the boot drive - partition "
                     "and format it with HDToolBox on the Amiga")
    has_pfs3 = any(s.dostype.startswith(("PFS", "PDS"))
                   for s in config.amiga_partitions)
    if config.pfs3_binary and has_pfs3:
        origin = detected.pfs3_source or Path(config.pfs3_binary).name
        lines.append(f"PFS3 handler: found ({origin})")
    elif has_pfs3:
        lines.append(f"PFS3 handler: {pfs3_missing()}")
    return "\n".join(lines)


def _describe_rebuild(config: builder.BuildConfig) -> str:
    """What rebuilding one drive will do, and - as plainly - what it will not.

    Nothing about the boot partition, the Kickstart or the layout: none of it
    is written, and describing it would read as though it were.
    """
    if not config.rewrite_drive:
        return "Choose the card and the drive on it to rebuild"
    spec = next((s for s in config.amiga_partitions
                 if s.name.upper() == config.rewrite_drive.upper()), None)
    label = spec.volume_name if spec and spec.volume_name else ""
    shown = (f"{config.rewrite_drive} ({label}:)" if label
             and label.upper() != config.rewrite_drive.upper()
             else config.rewrite_drive)
    size = (f", {human_size(spec.size)} {spec.dostype}"
            if spec and spec.size else "")
    lines = [f"Rebuilding {shown}{size}: erased, and filled again with:"]
    if config.os_cd:
        lines.append(f"  AmigaOS installed from {Path(config.os_cd).name}")
    elif config.install_amigaos:
        release = f"AmigaOS {config.adf_version}" if config.adf_version \
            else "AmigaOS"
        lines.append(f"  {release} installed from your floppy images")
    if spec and spec.content_folder:
        lines.append(f"  the contents of {Path(spec.content_folder).name}")
    if spec and spec.bootable and config.package_keys:
        lines.append(f"  {len(config.package_keys)} packages of software")
    if len(lines) == 1:
        lines.append("  nothing - it is left formatted and empty")
    lines.append("Left exactly as they are: the partition table, the boot "
                 "partition and every other drive")
    return "\n".join(lines)


# ------------------------------------------------------- machine driven setup

#  PiMiga keeps its WHDLoad collections split by chipset, so a machine that
#  cannot run a category simply does not get it copied.
AGA_ONLY_CATEGORIES = ["WHDLOAD/AGA", "WHDLOAD/CD32"]

#  PiMiga's System drive is around 9 GB, so give it headroom.
PIMIGA_SYSTEM_SIZE = 11 * GIB

#  Room on each PiMiga drive beyond what is copied onto it. PFS3 rounds every
#  small file up to a whole block, and a games drive is one people add to: a
#  fixed share of the card gave PiMiga's 11 GB of games an 11.4 GB drive.
PIMIGA_HEADROOM = 1.25


@functools.lru_cache(maxsize=16)
def folder_size(folder: str) -> int:
    """The bytes a folder holds, once per folder: PiMiga's do not change."""
    try:
        found = subprocess.run(["du", "-sb", folder], capture_output=True,
                               text=True, check=False)
        return int(found.stdout.split()[0])
    except (OSError, ValueError, IndexError):
        return sum(path.stat().st_size for path in Path(folder).rglob("*")
                   if path.is_file())


def _with_room(size: int) -> int:
    """``size`` and its headroom, in whole MiB."""
    return -(-int(size * PIMIGA_HEADROOM) // MIB) * MIB


def choose_system_source(display: machines.Display, disks: "Path | None",
                         card_size: int, requested: str = "auto") -> str:
    """Decide where the operating system comes from: "pimiga" or "adf".

    A ready-made system saves installing one, but PiMiga's is built around
    Picasso96 and ships saved screen-mode preferences, so on a machine being
    watched on its own video output it can boot to a screen nobody can see.
    That, and its size, is why the default is not simply "use what is there".
    """
    have = disks is not None and (disks / "System").is_dir()
    if requested == "none":
        return "none"
    if requested == "pimiga":
        return "pimiga" if have else "adf"
    if requested == "adf":
        return "adf"
    #  Choosing a PiMiga source means using it: take its system and adapt the
    #  graphics for the target, rather than quietly installing a different OS.
    return "pimiga" if have else "adf"


#  Where PiMiga keeps each drive, relative to its "disks" folder.
#  PiMiga's own assignment, from its Amiberry configuration: DH0:System,
#  DH1:Demos, DH2:Games, DH3:Work.  Copying "the PiMiga setup" means keeping
#  those device names and volume labels, not inventing new ones.
PIMIGA_DRIVES = [
    ("DH1", "Demos", 0.20),
    ("DH2", "Games", 0.55),
    ("DH3", "Work", 0.25),
]


def pimiga_disks(folder: str | Path) -> Path | None:
    """Find PiMiga's ``disks`` directory, given it or its parent."""
    folder = Path(folder)
    for candidate in (folder, folder / "disks", folder / "pimiga" / "disks"):
        if (candidate / "System").is_dir() and (candidate / "Games").is_dir():
            return candidate
    return None


def excluded_for(machine: machines.Machine) -> list[str]:
    """Content categories this machine cannot use."""
    return [] if machine.aga else list(AGA_ONLY_CATEGORIES)


def machine_setup(machine: machines.Machine, display: machines.Display,
                  target: str, target_is_device: bool, card_size: int,
                  detected: Detected, *, pimiga_folder: str = "",
                  hdmi: tuple[int | None, int | None] = (None, None),
                  system_size: int = DEFAULT_SYSTEM_SIZE,
                  boot_size: int = DEFAULT_BOOT_SIZE,
                  trapdoor_to_chip: bool = False,
                  system_source: str = "auto",
                  hdf_source: str = "",
                  work_partition: bool = True,
                  package_keys: list[str] | None = None,
                  prefer_rtg_screen: bool = True) -> builder.BuildConfig:
    """A complete card for one machine.

    The content is the same on every model - Workbench, WHDLoad, the games and
    demos.  What the machine decides is the Emu68 build, the Kickstart, the
    display settings, and which chipset-specific content is worth copying.
    """
    disks = pimiga_disks(pimiga_folder) if pimiga_folder else None
    if hdf_source and system_source in ("auto", "image"):
        source = "image"
    elif system_source == "image" and not hdf_source:
        source = choose_system_source(display, disks, card_size, "auto")
    else:
        source = choose_system_source(display, disks, card_size, system_source)
    config = quick_config(target, target_is_device, card_size, detected,
                          board=machine.board, system_size=system_size,
                          boot_size=boot_size,
                          install_os=source == "adf",
                          #  A source brings its own drives; otherwise the
                          #  caller decides whether a work drive is wanted.
                          work_partition=work_partition and not pimiga_folder)
    config.boot_options = machines.boot_options(machine, display, hdmi,
                                                trapdoor_to_chip)
    config.rtg_display = display.uses_rtg
    config.native_display = display.uses_native
    config.workbench_on_rtg = machines.workbench_on_rtg(display, prefer_rtg_screen)

    #  Prefer a Kickstart that suits this machine.
    if detected.kickstart is not None:
        roms = [detected.kickstart]
        best = best_rom_for_machine(roms, machine)
        if best is not None:
            config.kickstart_path = str(best.path)

    if not config.pfs3_binary and disks is not None:
        handler = find_pfs3_handler([str(disks / "System" / "L")])
        if handler is not None:
            config.pfs3_binary = str(handler[0])
    system = config.amiga_partitions[0]
    config.system_source = source
    if source == "image":
        #  Mirror the source image's own partition scheme onto the card.
        config.install_amigaos = False
        config.adf_folder = ""
        available = card_size - boot_size - 16 * MIB
        config.amiga_partitions = partitions_from_image(hdf_source, machine,
                                                        available)
        return config
    if source == "pimiga":
        #  Take the ready-made system instead of installing one from floppies.
        system.content_folder = str(disks / "System")
        system.volume_name = "System"
        system.dostype = "PFS3"
        system.overlays = []
        config.install_amigaos = False
        config.adf_folder = ""
        system_size = max(system_size, PIMIGA_SYSTEM_SIZE)
        #  Its own stack was set up for the emulator's network; on a PiStorm
        #  it needs one that drives the Pi's.
        config.package_keys = list(
            packages.to_get_online(machine, display)
            if package_keys is None else package_keys)
        config.package_chipset = machine.chipset.value
        config.package_display = display.value
    elif source == "none":
        #  Leave the drive to be partitioned and formatted on the Amiga.
        config.install_amigaos = False
        config.adf_folder = ""
        system.overlays = []
    else:
        #  A Workbench installed from floppies has never heard of WHDLoad, an
        #  archiver, or the installer most software expects. Every package is
        #  fetched from its publisher during the build, where there is a
        #  progress report to hang the download off, so the choice is all that
        #  travels with the configuration.
        #  The same recommendation the packages page makes, so a quick setup
        #  and the "suggest a set" button cannot disagree about what a
        #  sensible card carries.  This used to ask for the catalogue's
        #  ``default`` flags filtered by nothing but RTG, which knew nothing
        #  about the chipset and so offered chipset patches to a bare Pi.
        config.package_keys = list(
            packages.suggested(machine, display)
            if package_keys is None else package_keys)
        config.package_chipset = machine.chipset.value
        config.package_display = display.value

    if disks is not None:
        #  The system partition must take a fixed size now: the PiMiga drives
        #  that follow need somewhere to fit, and only one partition can be
        #  left to soak up whatever is spare.
        if source == "pimiga":
            system_size = max(system_size,
                              _with_room(folder_size(str(disks / "System"))))
        system.size = min(system_size, max(MIN_SYSTEM_SIZE,
                                           card_size - boot_size - 64 * MIB))
        exclude = excluded_for(machine)
        remaining = card_size - boot_size - system.size - 16 * MIB
        present = [(name, drive, share) for name, drive, share in PIMIGA_DRIVES
                   if (disks / drive).is_dir()]
        #  Each drive gets what is going on it, with room to spare; what is
        #  left over is shared out as before - games the lion's share, then
        #  demos - and work, the last, takes the rest.
        needed = [_with_room(folder_size(str(disks / drive)))
                  for _name, drive, _share in present]
        if remaining <= 0 or sum(needed) > remaining:
            raise ValueError(
                f"A {human_size(card_size)} card is too small for PiMiga: its "
                f"drives need about {human_size(system.size + sum(needed))} "
                f"with room to add to them.")
        spare = remaining - sum(needed)
        extra: list[builder.AmigaPartitionSpec] = []
        for index, (name, drive, share) in enumerate(present):
            last = index == len(present) - 1
            extra.append(builder.AmigaPartitionSpec(
                name=name, volume_name=drive,
                size=None if last else needed[index] + int(spare * share),
                dostype="PFS3", bootable=False, boot_priority=-128,
                content_folder=str(disks / drive),
                exclude=exclude if drive in ("Games", "Demos") else []))
        config.amiga_partitions = [system] + extra
    return config


def _aga_rank(rom: kickstart.RomInfo) -> int:
    """An AGA ROM first, one whose machine nothing says next, then the rest."""
    return {True: 2, None: 1}.get(rom.aga, 0)


def best_rom_for_machine(roms: list[kickstart.RomInfo],
                         machine: machines.Machine) -> kickstart.RomInfo | None:
    """Pick the Kickstart this machine would prefer, from those available."""
    wanted = machine.kickstarts

    def score(rom: kickstart.RomInfo) -> tuple:
        pair = (rom.version or 0, rom.revision or 0)
        rank = len(wanted) - wanted.index(pair) if pair in wanted else 0
        return (1 if rom.usable else 0, rank, _aga_rank(rom))

    usable = [r for r in roms if r.usable]
    return max(usable, key=score) if usable else None


SYSTEM_SOURCE_LABELS = {
    "image": "the files out of an Amiga hard disk image",
    "pimiga": "PiMiga's ready-made system (AmigaOS 3.9, Scalos)",
    "adf": "Workbench installed from your floppy images",
    "none": "none - the drive is left for HDToolBox on the Amiga",
    "cd": "AmigaOS installed from its CD image",
}


def describe_machine_setup(config: builder.BuildConfig,
                           machine: machines.Machine,
                           display: machines.Display,
                           detected: Detected) -> str:
    source = getattr(config, "system_source", "adf")
    described = SYSTEM_SOURCE_LABELS.get(source, source)
    #  These two tasks take the whole Amiga side from a file, whatever the
    #  system source says - it belongs to building a card from parts, and
    #  saying "installed from your floppy images" over an imported drive was
    #  simply untrue.
    if config.mode is builder.BuildMode.HDF:
        described = "whatever is on the drive in the image"
    elif config.mode is builder.BuildMode.IMAGE:
        described = "whatever is on the prepared image"
    #  A drive can be imported *and* the Workbench disks installed to fill in
    #  what it does not carry. Saying only where the drive came from left the
    #  summary looking as though the disks had been ignored.
    if config.install_amigaos and source != "adf":
        described += ", with Workbench from your floppy images filling in " \
                     "what it does not carry"
    #  What is actually providing the processor.  Naming the PiStorm board on
    #  a machine set to a plain accelerator described hardware that is not
    #  there, in the first line of the plan.
    accelerator = machines.Accelerator(getattr(config, "accelerator",
                                               "pistorm"))
    if accelerator is machines.Accelerator.PISTORM:
        fitted = machine.board_label
    elif accelerator is machines.Accelerator.ACCELERATOR:
        cpu = getattr(config, "accelerator_cpu", "")
        fitted = (f"an accelerator ({machines.Cpu(cpu).label})" if cpu
                  else "an accelerator")
    else:
        fitted = f"its own {machine.stock_cpu.label}"
    lines = [f"{machine.label} with {fitted}",
             f"Display: {display.label}",
             f"System: {described}"]
    if display.has_choice_of_screen:
        lines.append("Workbench opens on: "
                     + ("the RTG screen, leaving the Amiga's own output for "
                        "games and demos" if config.workbench_on_rtg else
                        "a native screen on the Amiga's own video output"))
    lines.append("")
    lines.append(describe(config, detected))
    #  Emu68's options are written to cmdline.txt on the FAT32 boot
    #  partition, so a card that has no boot partition has nowhere to put
    #  them and they will not reach the machine.  Listing them anyway
    #  promised settings that were never going to be written - the same
    #  fault as claiming Emu68 itself would be there.
    cmdline = config.boot_options.cmdline()
    if cmdline and not config.amiga_only \
            and not config.drives_target:
        lines.append(f"Emu68 options: {cmdline}")
    lines.append("")
    for note in machines.advice(machine, display):
        lines.append(f"- {note}")
    return "\n".join(lines)


def partitions_from_image(path: str | Path, machine: machines.Machine,
                          available: int) -> list[builder.AmigaPartitionSpec]:
    """Mirror the partition scheme of a source image.

    Whatever an imported drive was laid out as - one system partition, or a
    system plus games and work - is what the user expects to see on the card,
    so the scheme is taken from the source rather than imposed. Sizes are
    scaled to whatever space is actually available.
    """
    from . import builder as builder_module, rdb

    path = Path(path)
    with open(path, "rb") as handle:
        located = builder_module.find_rdb(handle)

    if located is None:
        #  A bare file system: one partition holding the lot.
        return [builder.AmigaPartitionSpec(
            "DH0", None, "PFS3", bootable=True, boot_priority=0,
            content_hdf=str(path))]

    table = located[1]
    sizes = [p.size_bytes(table.geometry) for p in table.partitions]
    total = sum(sizes) or 1
    exclude = excluded_for(machine)

    specs: list[builder.AmigaPartitionSpec] = []
    for index, partition in enumerate(table.partitions):
        last = index == len(table.partitions) - 1
        share = int(available * sizes[index] / total)
        name = rdb.dostype_name(partition.dostype)
        dostype = "PFS3" if name in ("PFS3", "PDS3") else (
            "FFS-INTL" if name.startswith("FFS") or name.startswith("OFS")
            else "PFS3")
        specs.append(builder.AmigaPartitionSpec(
            name=partition.drive_name,
            size=None if last else max(64 * MIB, share),
            dostype=dostype,
            bootable=partition.bootable,
            boot_priority=partition.boot_priority,
            content_hdf=str(path),
            content_hdf_partition=partition.drive_name,
            exclude=exclude if not partition.bootable else []))
    return specs


def describe_image_scheme(path: str | Path) -> str:
    """A one-line summary of what a source image contains."""
    from . import builder as builder_module
    try:
        with open(path, "rb") as handle:
            located = builder_module.find_rdb(handle)
    except OSError as error:
        return f"cannot read: {error}"
    if located is None:
        return "a single bare file system, with no partition table"
    from . import rdb
    table = located[1]
    parts = ", ".join(
        f"{p.drive_name} ({rdb.dostype_name(p.dostype)}"
        f"{', bootable' if p.bootable else ''})" for p in table.partitions)
    return f"{len(table.partitions)} partition(s): {parts}"


# ------------------------------------------------- what is inside an image

#  Markers that say what a drive can actually do.  A precise AmigaOS version is
#  not reliably recorded anywhere on disk - the obvious candidates give the
#  version of the *command*, not the system - so report capabilities, which is
#  what the choice actually turns on.
#  The first two are properties of any AmigaOS drive rather than of a package,
#  so they are stated here.  The rest are catalogue entries that said what
#  proves they are already installed: naming WHDLoad, Scalos and Picasso96 a
#  second time meant this list and the catalogue could disagree about where
#  each one lives, and a package added later was invisible to it.
SYSTEM_MARKERS = [
    ("bootable", "S/Startup-Sequence", "boots on its own"),
    ("workbench", "C/LoadWB", "has Workbench"),
] + [(package.key, where, f"has {package.label}")
     for package in packages.CATALOGUE for where in package.evidence]


@dataclasses.dataclass
class ImageSystem:
    """What an imported drive brings with it."""

    label: str = ""
    found: dict = dataclasses.field(default_factory=dict)
    error: str = ""

    @property
    def bootable(self) -> bool:
        return bool(self.found.get("bootable"))

    @property
    def needs_floppies(self) -> bool:
        """True when the image cannot supply an operating system itself.

        A Startup-Sequence is not an operating system. ClassicWB's drive has
        one and it is an *installer*: on the first boot it asks for a
        Workbench floppy and copies the copyright files off it, because
        Workbench is still sold. Without ``C:LoadWB`` there is no Workbench
        to start, whatever the boot script says.
        """
        return not (self.bootable and self.found.get("workbench"))

    def describe(self) -> str:
        if self.error:
            return f"could not be examined: {self.error}"
        if not self.bootable:
            return ("no operating system on this drive - install one from "
                    "floppy images, or it will not boot")
        if not self.found.get("workbench"):
            return ("boots, but brings no Workbench of its own: no C:LoadWB. "
                    "A drive like this expects the Workbench disks and takes "
                    "the copyright files from them, so add them as well")
        traits = [text for key, _path, text in SYSTEM_MARKERS
                  if key != "bootable" and self.found.get(key)]
        detail = f"; {', '.join(traits)}" if traits else ""
        return f"a complete system that {SYSTEM_MARKERS[0][2]}{detail}"


def installed_monitors(reader) -> list[str]:
    """Monitor drivers a system has installed, from DEVS:Monitors.

    STORAGE:Monitors is deliberately not consulted: AmigaOS ships the whole set
    there uninstalled, so its contents say nothing about what a system expects.
    """
    entry = reader.find("Devs/Monitors")
    if entry is None:
        return []
    handle = getattr(entry, "block", None)
    if handle is None:
        handle = getattr(entry, "anode", None)
    if handle is None:
        return []
    return [e.name for e in reader.listdir(handle)
            if not e.name.lower().endswith(".info")]


def check_image_for_machine(path: str | Path, machine: machines.Machine,
                            partition: str = "") -> list[str]:
    """Warn where an imported system expects more hardware than the target has.

    Plenty of ready-made drives are built for an A1200 and say so only by the
    display modes they install; put one on an A500 and Workbench opens in a mode
    the chipset cannot produce.
    """
    from . import amigaos

    warnings: list[str] = []
    try:
        reader, _label = amigaos.open_amiga_volume(path, partition)
    except Exception as error:  # noqa: BLE001 - reported, never raised at the user
        return [f"could not be examined: {error}"]
    try:
        monitors = installed_monitors(reader)
        beyond = machines.monitors_beyond(machine, monitors)
        if beyond:
            names = ", ".join(f"{n} (needs {c.value})" for n, c in beyond)
            warnings.append(
                f"installs display modes this machine cannot produce: {names}. "
                f"Workbench may open on a screen the {machine.chipset.value} "
                f"chipset cannot show.")
        if reader.find("Prefs/Env-Archive/Sys/ScreenMode.prefs") is not None \
                and beyond:
            warnings.append(
                "it also carries a saved screen mode, which is what Workbench "
                "will try to use; it is removed automatically when the display "
                "is the Amiga's own video output.")
    finally:
        try:
            reader.f.close()
        except Exception:  # noqa: BLE001
            pass
    return warnings


def finishable_install(path: str | Path, partition: str = "") -> bool:
    """Whether an imported drive is a distribution waiting to install itself.

    ClassicWB's drive boots into its own installer: it copies Commodore's
    files off a Workbench floppy and then puts the boot script it carries as
    T:Science in place of the installer's own. Both halves can be done while
    the card is built, and then it boots into the system instead.
    """
    from . import amigaos

    try:
        volume, _label = amigaos.open_amiga_volume(path, partition)
    except Exception:                            # noqa: BLE001 - not fatal
        return False
    try:
        return bool(volume.find("T/Science") and volume.find("S/Activate"))
    except Exception:                            # noqa: BLE001
        return False
    finally:
        try:
            volume.f.close()
        except Exception:                        # noqa: BLE001
            pass


def inspect_image_system(path: str | Path, partition: str = "") -> ImageSystem:
    """Look inside an image to see whether it brings its own operating system."""
    from . import amigaos

    try:
        reader, label = amigaos.open_amiga_volume(path, partition)
    except Exception as error:  # noqa: BLE001 - report, never raise at the user
        return ImageSystem(error=str(error))
    try:
        found = {}
        for key, location, _text in SYSTEM_MARKERS:
            try:
                found[key] = reader.find(location) is not None
            except Exception:  # noqa: BLE001 - a damaged tree is not fatal here
                found[key] = False
        return ImageSystem(label=label, found=found)
    finally:
        try:
            reader.f.close()
        except Exception:  # noqa: BLE001
            pass
