"""The build orchestrator: turns a :class:`BuildConfig` into a written card.

Three ways to end up with a bootable PiStorm card are supported:

``FRESH``
    Partition the card ourselves - a FAT32 boot partition holding Emu68 plus an
    empty type 0x76 partition carrying an Amiga RDB, ready for HDToolBox or an
    AmigaOS install.

``IMAGE``
    Write a pre-built image (PiMiga, Emu68 Hatcher, a backup of your own card)
    and then re-apply your own Emu68 build, Kickstart and video settings on top.

``HDF``
    Take an Amiga hard disk image (an ``.hdf`` with a Rigid Disk Block, as used
    by WinUAE, FS-UAE and HstWB Installer), build the boot partition around it
    and write it into the 0x76 partition.  Unlike a PiMiga ``.img`` this is the
    Amiga drive alone, with no partition table or boot partition of its own.

``CUSTOMISE``
    Leave the card's data alone and only refresh the boot partition.

All three finish with the same customisation pass, so a PiMiga card gets exactly
the same config.txt handling as one we partitioned ourselves.
"""
from __future__ import annotations

import contextvars
import dataclasses
import datetime
import enum
import io
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from . import (amigacd, amigafs, amigainfo, amigaos, amipi603, bootaddon, bootcfg, compat,
               content, devices, emu68, firstboot, hdfcheck, imgsrc,
               installed as installed_record, journal, kickstart, mbr, netconf, packages, pfs3, postwrite, rdb, readback,
               software as software_changes)
from .fat32 import Fat32
from .util import (MIB, Cancelled, Progress, align_up, copy_stream, human_size,
                   require_tool, run)

if TYPE_CHECKING:                       # the machine profiles are imported
    from . import machines              # lazily; this is for the annotations

SECTOR = 512
#  Below this a 'use the remaining space' drive is not worth
#  formatting, and PFS3 has too few reserved blocks to work with.
MIN_DRIVE = 16 * MIB
DEFAULT_BOOT_START = 8192          # 4 MiB in - the usual SD alignment
DEFAULT_BOOT_SIZE = 256 * MIB
RDB_RESERVED_BLOCKS = 2016


class BuildMode(enum.Enum):
    FRESH = "fresh"
    IMAGE = "image"
    HDF = "hdf"
    CUSTOMISE = "customise"
    #  One drive on a card that already exists, formatted and filled again;
    #  the partition table, the boot partition and every other drive are left
    #  exactly as they are.
    REWRITE = "rewrite"
    #  Not a build at all: reading the Amiga drives back out of a card as
    #  separate .hdf files. It lives here so that it reaches the card through
    #  the same job, the same progress and the same button as everything else,
    #  rather than growing a second way to run.
    EXPORT = "export"
    #  Reading a whole card into a compressed image, and writing one back. Like
    #  EXPORT they go through the same job and progress as a build. A backup
    #  reads ``target`` and writes ``backup_file``; a restore reads
    #  ``source_image`` and writes ``target``.
    BACKUP = "backup"
    RESTORE = "restore"
    #  A whole card made by AmiPi603's own card maker: AmigaOS 4.1 on an
    #  A1200. None of the other settings of a build apply to it.
    AMIPI603 = "amipi603"
    #  Software added to or taken off a card that is already built, one file
    #  at a time; nothing is formatted and nothing else on the card is touched.
    SOFTWARE = "software"


#  The modes that are not builds: nothing is put on a card but its own
#  contents, so the settings of a build do not apply.
COPY_MODES = (BuildMode.BACKUP, BuildMode.RESTORE)


#  The tasks that format Amiga drives and fill them, and so can install
#  AmigaOS and software: a new card, and one drive rebuilt on an existing one.
FILLS_DRIVES = (BuildMode.FRESH, BuildMode.REWRITE)


class Task(enum.Enum):
    """What somebody came to do, which decides the shape of everything else.

    The window used to offer the build mode as one setting among many, beside
    three switches - install Emu68, Emu68 only, Amiga drives only - that
    between them could describe a card nobody could boot: a boot partition
    with no Emu68 on it, or an .hdf chosen and then silently not written. A
    task fixes all four at once, so the combinations that do not work cannot
    be asked for; the build checks the same rules, whichever way a job
    reached it.
    """

    NEW_CARD = "new-card"           # Emu68 boot partition and Amiga drives
    PIMIGA = "pimiga"               # a new card built from PiMiga's drives
    SPLIT = "split"                 # a boot card, and the drives elsewhere
    BOOT_CARD = "boot-card"         # Emu68 only: the drives are elsewhere
    AMIGA_DRIVE = "amiga-drive"     # drives only, for the IDE or SCSI port
    PREPARED = "prepared"           # a finished image written as it is
    DRIVE_IMAGE = "drive-image"     # an .hdf with a boot partition around it
    REBUILD = "rebuild"             # one drive on an existing card
    SOFTWARE = "software"           # software added or removed in place
    UPDATE = "update"               # the boot partition of an existing card
    EXPORT = "export"               # drives read back out as .hdf files
    BACKUP = "backup"               # a whole card read into a compressed file
    RESTORE = "restore"             # a backup written back to a card
    AMIPI603 = "amipi603"           # AmigaOS 4.1 on an A1200, by AmiPi603

    @property
    def mode(self) -> BuildMode:
        return {Task.NEW_CARD: BuildMode.FRESH, Task.PIMIGA: BuildMode.FRESH,
                Task.SPLIT: BuildMode.FRESH,
                Task.BOOT_CARD: BuildMode.FRESH,
                Task.AMIGA_DRIVE: BuildMode.FRESH,
                Task.PREPARED: BuildMode.IMAGE,
                Task.DRIVE_IMAGE: BuildMode.HDF,
                Task.REBUILD: BuildMode.REWRITE,
                Task.SOFTWARE: BuildMode.SOFTWARE,
                Task.UPDATE: BuildMode.CUSTOMISE,
                Task.EXPORT: BuildMode.EXPORT,
                Task.BACKUP: BuildMode.BACKUP,
                Task.RESTORE: BuildMode.RESTORE,
                Task.AMIPI603: BuildMode.AMIPI603}[self]

    @property
    def emu68(self) -> bool | None:
        """Whether Emu68 goes on the card: decided, or None for a choice.

        Only where a boot partition already exists is leaving it alone a
        real choice - a prepared image or a card being updated keeps the
        Emu68 it has. A boot partition this build creates without one is a
        card that cannot start.
        """
        if self in (Task.PREPARED, Task.UPDATE):
            return None
        if self is Task.AMIPI603:
            return False                #  its firmware replaces Emu68
        return self in (Task.NEW_CARD, Task.PIMIGA, Task.SPLIT,
                        Task.BOOT_CARD, Task.DRIVE_IMAGE)

    @property
    def writes_boot_partition(self) -> bool:
        return self not in (Task.AMIGA_DRIVE, Task.REBUILD, Task.SOFTWARE,
                            Task.EXPORT, Task.BACKUP, Task.RESTORE)

    @property
    def fills_drives(self) -> bool:
        """Whether AmigaOS and software can be put on a drive."""
        return self in (Task.NEW_CARD, Task.PIMIGA, Task.SPLIT,
                        Task.AMIGA_DRIVE, Task.REBUILD)

    def shape(self, config: "BuildConfig") -> "BuildConfig":
        """``config`` made the shape this task says, keeping everything else."""
        emu68 = self.emu68
        return dataclasses.replace(
            config, mode=self.mode,
            drives_target=config.drives_target if self is Task.SPLIT else "",
            boot_only=self is Task.BOOT_CARD,
            amiga_only=self is Task.AMIGA_DRIVE,
            install_emu68=config.install_emu68 if emu68 is None else emu68,
            system_source=("pimiga" if self is Task.PIMIGA
                           else config.system_source))


def _local(label: str = "") -> dict:
    """Marks a setting that names a file, folder or device on this machine.

    The label says what it is to whoever is asked to supply it in its place;
    an empty one marks a setting that is local but is worked out, not chosen.
    """
    return {"local": label}


@dataclasses.dataclass
class AmigaPartitionSpec:
    name: str = "DH0"                  # device name, as AmigaDOS mounts it
    size: int | None = None            # bytes; None means "the rest of the card"
    dostype: str = "PFS3"
    bootable: bool = False
    boot_priority: int = 0
    #  A host directory to copy into this partition once it is formatted.  This
    #  is how a directory-based emulator drive (PiMiga's disks/System and the
    #  like) becomes a real Amiga partition.
    content_folder: str = ""
    #  An Amiga hard disk image whose *contents* are copied into this partition.
    #  Unlike importing an .hdf wholesale, this reads the files out and writes
    #  them back, so the graphics driver and anything else can be adapted on
    #  the way in - and the partition can be a different size or file system.
    content_hdf: str = ""
    #  Which partition to take, when the source has more than one.
    content_hdf_partition: str = ""
    #  The volume label, which is what Workbench shows.  A drive copied from
    #  elsewhere keeps its own name rather than being relabelled after its
    #  device.  Declared last so that positional construction stays stable.
    volume_name: str = ""
    #  Extra files or folders laid on top afterwards, as (host path, destination
    #  inside the partition).  Used to add WHDLoad to a Workbench installed
    #  from floppies, which has no idea such a thing exists.
    overlays: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    #  Paths within content_folder to leave out, matched case-insensitively
    #  against the start of each entry's relative path.  Chipset-specific game
    #  collections are skipped this way on machines that cannot run them.
    exclude: list[str] = dataclasses.field(default_factory=list)
    #  The kinds of software kept on this drive rather than the one the
    #  machine boots from: packages.Category values.  Only a package's own
    #  drawers move - what it puts into AmigaOS's places stays with AmigaOS.
    software: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class BuildConfig:
    mode: BuildMode = BuildMode.FRESH
    #  /dev/sdX or a path to an .img file
    target: str = dataclasses.field(
        default="", metadata=_local('target card or image'))
    target_is_device: bool = dataclasses.field(
        default=False, metadata=_local(''))
    #  The root of the cache to use - the folder holding ``packages/``, not
    #  ``packages/`` itself. Only set when the build is handed to a privileged
    #  helper, which runs as root and would otherwise look in /root/.cache and
    #  find none of the archives the user has.
    cache_root: str = dataclasses.field(
        default="", metadata=_local(''))
    image_size: int = 8 * 1024 * MIB   # only used when creating a new .img file

    #  Emu68
    variant: str = "pistorm32lite"
    release_tag: str = ""              # empty means "the newest stable release"
    #  A kernel published outside the official release, laid over it. Empty is
    #  the official kernel, which is what nearly every card wants.
    kernel_key: str = ""
    #  a local zip instead of downloading
    emu68_archive: str = dataclasses.field(
        default="", metadata=_local('Emu68 archive'))
    #  already-unpacked files (see below)
    emu68_prepared_dir: str = dataclasses.field(
        default="", metadata=_local(''))
    install_emu68: bool = True

    #  Source image (IMAGE mode) / Amiga hard disk image (HDF mode)
    source_image: str = dataclasses.field(
        default="", metadata=_local('card image to start from'))
    hdf_image: str = dataclasses.field(
        default="", metadata=_local('Amiga hard disk image'))

    #  Partitioning (FRESH mode)
    boot_size: int = DEFAULT_BOOT_SIZE
    #  A card with the Emu68 boot partition and nothing else. The Amiga's
    #  storage is then somebody else's problem - a second SD in a CF adapter,
    #  a real hard disk on the IDE port, whatever the machine already has -
    #  and this tool has no business formatting a drive that is not going to
    #  be used. Distinct from an empty partition, which still takes the rest
    #  of the card and still appears on the desktop asking to be initialised.
    boot_only: bool = False
    #  The drive to rebuild, by its device name, when the task is to rewrite
    #  one drive on an existing card. Its size, file system and whether it is
    #  the one the machine boots from are read off the card, not chosen.
    rewrite_drive: str = ""
    #  Change software: the drive to change (the one the Amiga boots from if
    #  empty) and the packages to take off.  ``package_keys`` are the ones to
    #  put on; what is neither is left as it is.
    software_drive: str = ""
    software_remove: list[str] = dataclasses.field(default_factory=list)
    #  A folder of Kickstart ROMs for WHDLoad, each recognised and copied to
    #  Devs/Kickstarts under the name WHDLoad looks for. Empty: the folder
    #  the card's own Kickstart was chosen from.
    whdload_kickstarts: str = dataclasses.field(
        default="", metadata=_local('folder of extra Kickstart ROMs'))
    #  Packages whose optional media - screenshots, descriptions - was asked
    #  for, by key. Offered, never assumed.
    with_media: list[str] = dataclasses.field(default_factory=list)
    #  A PiStorm whose Amiga drives are not on the card it boots from - a CF
    #  card on an A1200's IDE port, say. The Pi's boot card is ``target``;
    #  the drives, with Workbench and the software on them, go here, and the
    #  two are written by one build from one set of choices.
    drives_target: str = dataclasses.field(
        default="", metadata=_local('target for the Amiga drives'))
    drives_target_is_device: bool = dataclasses.field(
        default=False, metadata=_local(''))
    drives_image_size: int = 8 * 1024 * MIB
    #  The mirror of boot_only: Amiga drives and no Emu68 boot partition at
    #  all.  A real accelerator with an IDE interface reads a Rigid Disk Block
    #  at block 0 and knows nothing about an MBR, so a card for one carries no
    #  partition table - the RDB *is* the partition table.
    amiga_only: bool = False
    amiga_partitions: list[AmigaPartitionSpec] = dataclasses.field(
        default_factory=lambda: [AmigaPartitionSpec("DH0", None, "FFS-INTL", True, 0)])
    #  optional pfs3aio to embed in the RDB
    pfs3_binary: str = dataclasses.field(
        default="", metadata=_local('PFS3 handler'))
    #  Optional software, fetched from its publisher while the card is built
    #  and cached between builds.
    package_keys: list[str] = dataclasses.field(default_factory=list)
    #  The answers to packages' questions, as {package key: {choice key:
    #  value}}. A question not answered takes its default.
    package_choices: dict[str, dict[str, str]] = dataclasses.field(
        default_factory=dict)
    #  What to do when a drive being imported already has a program that was
    #  ticked here. The file system creates files and never overwrites them,
    #  so whichever lands first wins - and that used to be settled by the
    #  order the build happened to run in rather than by anybody's choice.
    replace_older_software: bool = True
    #  Software the prepared drive arrives with that the user does not want.
    #  A ready-made distribution has its own idea of what belongs on a card -
    #  ClassicWB FULL carries thirty of them in Programs alone - and until
    #  now it was all of it or none. Each entry is a drawer, left out whole
    #  by the same rule that removes a superseded older copy.
    leave_out: list[str] = dataclasses.field(default_factory=list)
    #  Icons to take off the Workbench desktop. Deliberately not ``leave_out``:
    #  these files are staying exactly where they are, and taking the line out
    #  of ``.backdrop`` puts the icon back in its own drawer rather than
    #  removing anything.
    off_desktop: list[str] = dataclasses.field(default_factory=list)
    #  Packages the user was told do not suit this card, or are a poor
    #  choice on its AmigaOS, and chose to install anyway. Without this the
    #  build leaves out what does not suit; with it, the user's word holds.
    against_advice: list[str] = dataclasses.field(default_factory=list)
    package_chipset: str = ""          # a machines.Chipset value
    package_display: str = ""          # a machines.Display value

    #  Installing AmigaOS from Workbench floppy images
    install_amigaos: bool = False
    #  Apply PiStorm compatibility fixes to copied systems automatically.
    fix_compatibility: bool = True
    #  Where the operating system came from ("adf" or "pimiga"); informational.
    system_source: str = "adf"
    #  Whether the machine is being watched on an RTG display, which decides
    #  whether an emulator's graphics driver is replaced or simply removed.
    rtg_display: bool = False
    #  Whether the Amiga's own video output is also in use.  Both can be true:
    #  RTG on the Pi's HDMI with a monitor still on the Amiga's video port.
    native_display: bool = False
    #  Which of the two Workbench should open on when there is a choice.
    workbench_on_rtg: bool = True
    #  A folder of known-good replacement files, used if a source file cannot
    #  be read (a transient error on a loop-mounted image, say).
    spare_files_folder: str = dataclasses.field(
        default="", metadata=_local('folder of spare files'))
    adf_folder: str = dataclasses.field(
        default="", metadata=_local('folder of Workbench floppy images'))
    adf_version: str = ""              # "" means "work it out from the disks"
    amiga_volume_name: str = "Workbench"

    #  Installing AmigaOS from its CD image.  A disc is a separate source from
    #  ``adf_folder`` rather than another version of it - even the 3.2 disc,
    #  which holds floppy images but is installed by its own script.
    #  the .iso to install from
    os_cd: str = dataclasses.field(
        default="", metadata=_local('AmigaOS CD image'))
    os_cd_release: str = ""            # an amigacd release; "" reads the disc
    #  What the disc's installer would have asked, as amigacd.Option keys.
    #  None is nobody having been asked, which leaves each at its default;
    #  an empty list is every one of them having been turned down.
    os_cd_options: list[str] | None = None
    #  FamiOS's licence has to be accepted before it is fetched and installed,
    #  as its own installer asks. famios_startup and famios_build are set by
    #  the build once it has installed it: the S:User-Startup blocks that
    #  go with it, and the build stamp and checksum it came from.
    famios_licence_accepted: bool = False
    famios_startup: list[str] = dataclasses.field(default_factory=list)
    famios_build: str = ""
    #  When installers run: ``firstboot.NOW`` installs everything the build
    #  can reproduce while the card is made, and has the installers only the
    #  publisher's own script can apply run on the first boot;
    #  ``FIRST_BOOT`` has every package's own installer run then, FamiOS's
    #  included; ``LEAVE`` stages them in Storage/Install for the owner.
    installers: str = firstboot.DEFAULT
    #  Set by the build when FamiOS's installer was staged rather than run:
    #  its drawer on the card.
    famios_staged: str = dataclasses.field(
        default="", metadata=_local(''))
    #  The BoingBag archives to apply on top, and which of the packs in them
    #  to use.  Empty means every pack the archives hold that is on by default.
    boingbag_archives: list[str] = dataclasses.field(
        default_factory=list, metadata=_local('BoingBag archives'))
    boingbags: list[str] = dataclasses.field(default_factory=list)
    #  Whether a locked pack may be applied by running its own Updater under
    #  FS-UAE.  Off leaves those fixes out, and the build says which.
    boingbag_emulator: bool = True

    #  What is providing the processor.  A PiStorm always clears AmigaOS's
    #  processor requirements, but the machine model has to be able to say so
    #  rather than have it assumed - and a stock 68000 machine cannot run 3.5
    #  or 3.9 at all.
    accelerator: str = "pistorm"       # a machines.Accelerator value
    accelerator_cpu: str = ""          # a machines.Cpu value, when fitted
    #  Which Amiga the card is for.  The chipset alone cannot answer this, and
    #  two things now need the machine itself: whether its processor can run
    #  AmigaOS 3.5 or 3.9, and which of a BoingBag's per-machine drivers to
    #  install - an A1200's IDE driver on an A500 would be inventing hardware.
    machine_key: str = ""
    #  Which Raspberry Pi is on the PiStorm board, as a machines.Pi value.
    #  Empty means the board's default. Nothing else on a card depends on it -
    #  the boot partition carries a device tree for every model - but the USB
    #  controller does: a Pi 3 has no xHCI, so software that drives one cannot
    #  honestly be offered until this has been answered.
    pi_model: str = ""
    #  Which of the Pi's USB paths the Amiga is given, as a machines.UsbPort
    #  value; empty means none, which is every card with no USB stack on it.
    #  It decides two things that must agree: the unit number on the
    #  AddUSBHardware line in S:User-Startup, and whether config.txt turns the
    #  onboard OTG socket into a host port.
    usb_port: str = ""
    #  How much chip RAM the machine has, in KB; 0 means the model's stock
    #  figure. The chipset's own memory, which an Agnus decides the size of -
    #  so it is a fact about somebody's machine, not something derivable.
    chip_ram: int = 0
    #  Add-ons installed onto the Emu68 boot partition rather than onto an
    #  Amiga drive, as bootaddon keys. Each is finished on the Amiga by its
    #  own installer; what happens here is the step its instructions ask a
    #  Windows PC for.
    boot_addons: list[str] = dataclasses.field(default_factory=list)

    #  AmigaOS 4.1 by AmiPi603's own card maker (BuildMode.AMIPI603). The
    #  Kickstart and Wi-Fi settings below are the ones other builds use.
    #  The AmiPi603 release tag; empty is the newest.
    amipi603_tag: str = ""
    amipi603_iso: str = dataclasses.field(
        default="", metadata=_local('AmigaOS 4.1 FE Classic ISO'))
    #  Official OS4 update archives, in the order they are applied.
    amipi603_updates: list[str] = dataclasses.field(
        default_factory=list, metadata=_local('OS4 update files'))
    amipi603_video: str = "pal"        # "pal" or "ntsc"
    #  MB; 0 fits the system drive to the card, and no Work drive is none.
    amipi603_system_mb: int = 0
    amipi603_work_mb: int = 0
    amipi603_network: str = "ethernet"  # "ethernet" or "wifi"
    #  A remote console with no password.
    amipi603_console: bool = False

    #  Boot configuration
    boot_options: bootcfg.BootOptions = dataclasses.field(
        default_factory=bootcfg.BootOptions)
    kickstart_path: str = dataclasses.field(
        default="", metadata=_local('Kickstart file'))
    kickstart_key: str = dataclasses.field(
        default="", metadata=_local('Kickstart key file'))
    kickstart_name: str = "kick.rom"
    wifi_ssid: str = ""
    wifi_password: str = ""
    wifi_country: str = "GB"
    #  The Amiga's own network, for whichever TCP/IP stack is on the card:
    #  ``dhcp`` or ``static``, and the address, mask and gateway of a static
    #  one. The name servers and host name apply to either. One setting for
    #  the card, because a stack that carries one interface cannot be given
    #  two addresses.
    net_mode: str = netconf.DHCP
    net_address: str = ""
    net_netmask: str = ""
    net_gateway: str = ""
    net_dns1: str = ""
    net_dns2: str = ""
    net_hostname: str = ""

    #  Output shape: a whole SD card, or just an Amiga hard disk image
    output_hdf: bool = False
    #  BACKUP only: the compressed file to make, and how.
    backup_file: str = dataclasses.field(
        default="", metadata=_local('file to write the backup to'))
    backup_format: str = "xz"          # "xz" or "zst"
    backup_used_only: bool = False     # stop after the last partition
    #  RESTORE only: the checksum file is required unless this waives it, and
    #  a card is written only once the person has been asked.
    restore_skip_checksum: bool = False
    #  Read a card back after writing it and compare, to catch a fake or
    #  failing card or a bad reader. Only a device is read back.
    verify_write: bool = True
    restore_confirmed: bool = dataclasses.field(
        default=False, metadata=_local(''))
    #  EXPORT only: which drives to lift out, and where to put them.
    export_drives: list[str] = dataclasses.field(default_factory=list)
    export_dir: str = dataclasses.field(
        default="", metadata=_local('folder to export to'))
    #  Repair the RDB of an imported image for PiStorm compatibility
    repair_rdb: bool = True
    #  After writing a prepared system, clear a saved screen mode that would
    #  put Workbench on a screen this machine has not got.  Off by default:
    #  it edits a system the user chose deliberately.
    patch_display: bool = False

    #  Post-processing
    expand_to_fill: bool = False
    #  Partitions to create in whatever space an imported drive leaves unused.
    #  Sizes are honoured in order; the last one with size None takes the rest.
    extra_partitions: list[AmigaPartitionSpec] = dataclasses.field(
        default_factory=lambda: [AmigaPartitionSpec("DH1", None, "PFS3", False, -128)])
    extra_boot_files: list[str] = dataclasses.field(
        default_factory=list, metadata=_local('extra boot files'))

    def choice_problems(self) -> list[str]:
        """Answers that name no package, question or option."""
        problems: list[str] = []
        for key, answers in (self.package_choices or {}).items():
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is None:
                problems.append(f"Choices are given for {key}, which is not "
                                f"a package.")
                continue
            asked = {choice.key: choice for choice in package.choices}
            for name, value in answers.items():
                choice = asked.get(name)
                if choice is None:
                    problems.append(
                        f"{package.label} has no choice called {name}"
                        + (f"; it has {', '.join(asked)}." if asked
                           else " or any other."))
                elif value not in choice.values:
                    problems.append(
                        f"{value} is not an option of {package.label} "
                        f"{choice.key}; the options are "
                        f"{', '.join(choice.values)}.")
        return problems

    def choice_concerns(self) -> list[str]:
        """Answers that will not be used, and why."""
        said: list[str] = []
        on_card = set(packages.expand(self.package_keys or [],
                                      self.os_release()))
        for key in self.package_choices or {}:
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is None:
                continue
            if key not in on_card:
                said.append(f"{package.label} is not chosen, so its choices "
                            f"are ignored.")
            elif self.installers != firstboot.NOW and package.staged:
                said.append(f"{package.label} is installed by its own "
                            f"installer, which asks its questions itself, so "
                            f"the choices made here are ignored.")
        return said

    def concerns(self, boot_card_built: bool = False) -> list[str]:
        """Choices that will build, and probably are not what was meant.

        Distinct from validate(), which refuses. These are combinations that
        produce a working card doing something other than what the settings
        suggest - a games drive with nothing able to launch a game, a card
        told to use an RTG screen with no RTG driver on it. They are said
        before anything is written, and the build goes ahead anyway.
        """
        if self.drives_target and not self.shape_problems():
            #  The drives half is told its boot card is being written too,
            #  so it does not ask for one to be built separately.
            said = self.drives_part().concerns(boot_card_built=True)
            said += [c for c in self.boot_card_part().concerns()
                     if c not in said]
            said.extend(self.wifi_concerns())
            return said
        if self.mode in COPY_MODES:
            return []                  # no machine, display or software
        if self.mode is BuildMode.AMIPI603:
            return amipi603.config_concerns(self)
        said: list[str] = []
        keys = set(self.package_keys or ())
        left_out = self.unsuited_packages()
        #  Everything else advised against goes on - an AmigaOS concern is
        #  advice, and a hardware one was overruled - but is always said.
        for label, reasons in self.advised_against().items():
            if label not in left_out:
                said.append(f"{label} is not advised: " + " ".join(reasons))
        said.extend(self.unverified_emu68_concerns())
        said.extend(self.wifi_concerns())
        said.extend(self.choice_concerns())
        said.extend(self.boot_option_concerns())
        #  Floppies chosen, and the drive they would go on filled from
        #  somewhere else: the drive wins and the install is skipped. That is
        #  right when it was meant - a drive that brings its own Workbench -
        #  and a surprise when a layout from an earlier choice was kept.
        if self.install_amigaos and _boot_drive_is_filled(self):
            boot = next((p for p in self.amiga_partitions if p.bootable), None)
            source = (boot.content_folder or boot.content_hdf) if boot else ""
            said.append(f"Workbench from the floppy images is chosen, but the "
                        f"drive it would go on is filled from "
                        f"{Path(source).name}, so the floppies only fill in "
                        f"what that does not bring.")
        dropped = [key for key in (self.boot_addons or [])
                   if key not in {a.key for a in self.chosen_addons()}]
        if dropped:
            said.append(f"{', '.join(dropped)} cannot go on this card's boot "
                        f"partition and will be left out.")
        filled = [p for p in self.amiga_partitions
                  if p.content_folder or p.content_hdf]
        names = " ".join((p.volume_name or p.name) + " " + (p.content_folder or "")
                         for p in filled).lower()

        #  Which packages are about content, and which words in a drive's
        #  name say so, are declared on the packages themselves.  Naming
        #  WHDLoad and iGame here meant a package added later got no such
        #  check, and it read as though those two were the only software a
        #  card's content could depend on.
        for package in packages.CATALOGUE:
            if not package.content_words:
                continue
            about = any(word in names for word in package.content_words)
            if package.needed_for_content and about and package.key not in keys \
                    and not self._system_carries(package):
                said.append(
                    f"There are games or demos on this card and "
                    f"{package.label} is not installed, so nothing on it can "
                    f"launch them.")
            if package.wants_content and package.key in keys and not any(
                    word in (p.volume_name or p.name).lower()
                    for p in filled for word in package.content_words):
                said.append(
                    f"{package.label} is installed and no drive is being "
                    f"filled with games, so it will open on an empty list.")
        #  Two packages that patch the same part of Workbench.  The window
        #  does ask, the moment a second one is switched on by hand - but
        #  only then.  Rows settled by restoring a saved setup, by the
        #  suggested load or by the display forcing a package on are set
        #  without a question, deliberately, because a dialog in answer to
        #  nothing the person did is an interruption.  The effect was that a
        #  saved job carrying both NewIcons and DefIcons44 built a card with
        #  two default icon systems and said nothing anywhere, and the second
        #  one was only found by its installer stalling half way through.
        #
        #  A rule that lives in one code path is this project's recurring
        #  defect, so it is said here as well, where every build passes.  The
        #  roles come off the packages, so a pair added later is covered
        #  without touching this.
        by_role: dict[str, list[str]] = {}
        for key in sorted(keys):
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is not None and package.role:
                by_role.setdefault(package.role, []).append(package.label)
        for role, rivals in sorted(by_role.items()):
            if len(rivals) < 2:
                continue
            if role in packages.EXCLUSIVE_ROLES:
                kept = next(packages.CATALOGUE_BY_KEY[k].label
                            for k in packages.settle_alternatives(
                                self.package_keys or [])
                            if k in packages.CATALOGUE_BY_KEY
                            and packages.CATALOGUE_BY_KEY[k].role == role)
                said.append(f"{', '.join(rivals)} are both a {role} and "
                            f"cannot share a card; only {kept} is installed.")
                continue
            named = ", ".join(rivals[:-1]) + " and " + rivals[-1]
            said.append(
                f"{named} are both a {role} system and patch the same part "
                f"of Workbench, so the card will carry two of them.")
        #  Whatever the catalogue says an RTG screen cannot do without.  The
        #  package used to be named here, which meant this warning and the
        #  ``essential`` flag it is really about could disagree.
        for package in packages.CATALOGUE:
            if not (package.rtg_only and package.essential):
                continue
            #  Not asked of a card with no Amiga drive: it installs no
            #  software, so it has none missing. The Pi's half of a split
            #  build was saying Picasso96 was not being installed while the
            #  drives half was installing it.
            if self.rtg_display and package.key not in keys \
                    and not self.boot_only and not self.os_cd \
                    and not any(p.content_hdf or p.content_folder
                                for p in self.amiga_partitions if p.bootable):
                said.append(
                    f"This card is set up for an RTG screen on the Pi's HDMI "
                    f"output, but {package.label} is not being installed and "
                    f"no system is being imported that might carry it, so "
                    f"there will be no RTG screen to open on.")
        if self.workbench_on_rtg and not self.rtg_display:
            said.append(
                "Workbench is set to open on the RTG screen, and this card "
                "has no RTG display configured.")
        #  A drive for the IDE port behind a PiStorm carries Picasso96 and
        #  Emu68's driver for it, but the Pi's side of the screen - its HDMI
        #  mode and the memory the driver draws in - is in config.txt on the
        #  PiStorm's own card, which this build does not write.
        if self.amiga_only and self.rtg_display and self.on_a_pistorm() \
                and not boot_card_built:
            said.append(
                "This drive is set up for an RTG screen on the Pi's HDMI, "
                "and the Pi's half of that lives on the PiStorm's own card. "
                "Build that one with “Emu68 only, no Amiga drive” "
                "and the same display, or RTG will have no memory to draw in.")
        #  RTG is still offered without a PiStorm - the drive may go into a
        #  machine with an RTG card of its own - but the board Picasso96 is
        #  told to drive is Emu68's, which only a PiStorm has.
        if self.rtg_display and not self.on_a_pistorm() and any(
                packages.CATALOGUE_BY_KEY[key].rtg_only
                for key in keys if key in packages.CATALOGUE_BY_KEY):
            said.append(
                "This machine has no PiStorm, and Picasso96 is installed with "
                "Emu68's VideoCore as its board. An RTG card of its own needs "
                "that card's driver in Devs/Monitors and its BOARDTYPE in the "
                "Picasso96 monitor icon.")
        if not self.install_amigaos and not filled and not self.os_cd \
                and not self.boot_only \
                and self.mode is BuildMode.FRESH:
            said.append(
                "Nothing is being put on the Amiga drives: no Workbench, no "
                "imported drive and no folder, so the card will boot to a "
                "screen asking for a disk.")
        #  A boot-only card has nowhere to put any of it. Saying so beats
        #  writing a card that quietly ignored half of what was chosen: the
        #  ticks stay where they are, so turning the option off again brings
        #  them all back.
        if self.boot_only and self.mode is BuildMode.FRESH:
            ignored = []
            if self.install_amigaos:
                ignored.append("the Workbench install")
            if keys:
                ignored.append(f"{len(keys)} package(s)")
            if filled:
                ignored.append(f"{len(filled)} drive(s) to fill")
            if ignored:
                said.append(
                    f"This card is Emu68 and the Kickstart only, so "
                    f"{', '.join(ignored)} will not be written - there is no "
                    f"Amiga drive on it to write them to.")
        #  Only the ones that are actually missing.  This asked whether a
        #  package *can* be fetched and never whether it already had been, so
        #  a card built from a cache that held Roadshow opened its log with a
        #  warning that Roadshow would be left out and then installed it
        #  fifteen lines later.  A warning that is wrong as often as it is
        #  right teaches people to skip the warnings.
        by_hand = []
        for key in sorted(keys):
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is None or package.download is None:
                continue
            if not package.download.manual:
                continue
            try:
                here = (packages.cache_dir()
                        / package.archive(self.cpu()).filename)
                if here.is_file() and here.stat().st_size:
                    continue
            except OSError:
                pass                    # cannot look: warn, as before
            by_hand.append(package.label)
        if by_hand:
            said.append(
                f"{', '.join(by_hand)} cannot be downloaded here - its "
                f"publisher serves it only to a browser - so put the archive "
                f"in {packages.cache_dir()} first, or it will be left out.")
        #  A startup line carries placeholders the hardware fills in - which
        #  USB socket the card was built for, and anything of that kind added
        #  later. Where the card cannot answer one, the line is not written at
        #  all, which is right and which nobody would otherwise notice: the
        #  software lands, Workbench shows it, and it was never started.
        settings = self.startup_settings()
        unstarted = []
        for key in sorted(keys):
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is None or not package.startup or package.startup_files:
                continue
            if packages.complete_startup(package, [], settings) is None:
                unstarted.append(package.label)
        if unstarted:
            said.append(
                f"{', '.join(unstarted)} would be installed but not started: "
                f"its startup line needs a setting this card has not got, so "
                f"the line is left out rather than written with a gap in it.")
        return said

    def package_screen(self) -> tuple["machines.Chipset", "machines.Display"]:
        """The chipset and display the software is chosen for."""
        from . import machines                              # noqa: PLC0415
        return ((machines.Chipset(self.package_chipset)
                 if self.package_chipset else machines.Chipset.AGA),
                (machines.Display(self.package_display)
                 if self.package_display else machines.Display.NATIVE))

    def machine(self) -> "machines.Machine":
        """The Amiga this card is for, defaulting the way the rest of the tool does."""
        from . import machines                              # noqa: PLC0415
        return machines.MACHINES_BY_KEY.get(self.machine_key or "a1200",
                                            machines.MACHINES_BY_KEY["a1200"])

    def driver_flavour(self) -> str:
        """Which build of the Emu68 driver stack this card's kernel wants.

        Drivers compiled against the unmerged cache extensions only work on a
        kernel that has them, so this follows the kernel and nothing else.
        """
        kernel = emu68.KERNELS_BY_KEY.get(self.kernel_key)
        return kernel.driver_flavour if kernel else ""

    def pi(self) -> "machines.Pi":
        """The Raspberry Pi on the board."""
        return self.machine().pi_fitted(self.pi_model)

    def _cd_requirement_problems(self) -> list[str]:
        """What the chosen CD, options, processor and ROM rule out.

        The same check the build makes once the CD is read, made here so a
        card that cannot work is refused before anything is written.
        """
        from . import amigacd, kickstart, machines            # noqa: PLC0415
        release = amigacd.RELEASES_BY_KEY.get(self.os_cd_release)
        if release is None and not self.os_cd_release \
                and self.os_cd and Path(self.os_cd).is_file():
            #  A job that names the disc and not its release: read it.
            release = amigacd.identify(self.os_cd).release
        if release is None:
            return []
        accelerator = machines.Accelerator(self.accelerator or "pistorm")
        card_cpu = (machines.Cpu(self.accelerator_cpu)
                    if self.accelerator_cpu else None)
        rom_version = None
        if accelerator is machines.Accelerator.PISTORM \
                and not self.amiga_only and self.install_emu68 \
                and self.kickstart_path \
                and Path(self.kickstart_path).is_file():
            rom_version = kickstart.identify(self.kickstart_path,
                                             self.kickstart_key).version
        return amigacd.requirements(
            release, self.machine(), accelerator, card_cpu=card_cpu,
            kickstart_version=rom_version, options=self.os_cd_options)

    def cpu(self) -> "machines.Cpu":
        """The processor that will actually run this card."""
        from . import machines                              # noqa: PLC0415
        accelerator = machines.Accelerator(self.accelerator or "pistorm")
        card_cpu = (machines.Cpu(self.accelerator_cpu)
                    if self.accelerator_cpu else None)
        return self.machine().cpu_fitted(accelerator, card_cpu)

    def software_change_problems(self) -> list[str]:
        """What stops software being changed on an existing card, from the
        job alone.  What the card holds is checked when it is read."""
        problems: list[str] = []
        if not self.target:
            problems.append("No target selected.")
        elif not self.target_is_device and not Path(self.target).is_file():
            problems.append(f"{self.target} does not exist: changing "
                            f"software needs the card or image that "
                            f"already has it.")
        if not self.package_keys and not self.software_remove:
            problems.append("Choose software to add or to take off.")
        problems += [f"Unknown software: {key}."
                     for key in [*self.package_keys, *self.software_remove]
                     if key not in packages.CATALOGUE_BY_KEY]
        problems += [f"{packages.CATALOGUE_BY_KEY[key].label} is both added "
                     f"and taken off."
                     for key in self.package_keys
                     if key in self.software_remove
                     and key in packages.CATALOGUE_BY_KEY]
        return problems

    def _software_problems(self) -> list[str]:
        """What stops software being kept on the drives chosen for it."""
        problems: list[str] = []
        kinds = {category.value for category in packages.Category}
        keeper: dict[str, str] = {}
        for spec in self.amiga_partitions:
            if spec.bootable:
                continue
            for kind in spec.software:
                if kind not in kinds:
                    problems.append(f"{spec.name} is set to keep "
                                    f"\"{kind}\", which is not a kind of "
                                    f"software this tool installs.")
                elif kind in keeper:
                    problems.append(f"{kind} is set to be kept on both "
                                    f"{keeper[kind]} and {spec.name}; "
                                    f"choose one.")
                else:
                    keeper[kind] = spec.name
            if spec.software and not spec.dostype.upper().startswith(
                    ("FFS", "PFS", "PDS")):
                problems.append(f"{spec.name} is set to {spec.dostype}; "
                                f"software can only be put on an FFS or "
                                f"PFS3 drive.")
        return problems

    def _system_carries(self, package: "packages.Package") -> bool:
        """Whether the system drive being copied in has this package already.

        PiMiga brings its own WHDLoad, and a card built from it was told
        nothing could launch its games.  Read from the drive by the paths
        the package says prove it is there.
        """
        boot = next((spec for spec in self.amiga_partitions if spec.bootable),
                    None)
        source = (boot.content_folder or boot.content_hdf) if boot else ""
        if not source or not package.evidence or not Path(source).exists():
            return False
        try:
            reader, _label = amigaos.open_amiga_volume(
                source, boot.content_hdf_partition)
        except Exception:                                    # noqa: BLE001
            return False
        try:
            return any(reader.find(path) is not None
                       for path in package.evidence)
        except Exception:                                    # noqa: BLE001
            return False
        finally:
            try:
                reader.f.close()
            except OSError:
                pass

    def pimiga_disks(self) -> Path | None:
        """PiMiga's drives, when its System is this card's system."""
        if self.system_source != "pimiga":
            return None
        boot = next((spec for spec in self.amiga_partitions if spec.bootable),
                    None)
        if boot is None or not boot.content_folder:
            return None
        return Path(boot.content_folder).parent

    def _pimiga_problems(self) -> list[str]:
        """What stops PiMiga's system running on this machine.

        PiMiga's own requirements, read from the configuration that runs it,
        held against the machine this card is for - whichever way the build
        came to use PiMiga.
        """
        disks = self.pimiga_disks()
        if disks is None or not (disks / "System").is_dir():
            return []
        from . import pimiga                                  # noqa: PLC0415
        kickstart_version = None
        if self.kickstart_path and Path(self.kickstart_path).is_file():
            kickstart_version = kickstart.identify(
                self.kickstart_path, self.kickstart_key or None).version
        return pimiga.problems(pimiga.needs_cached(str(disks)),
                               rtg_display=self.rtg_display,
                               on_a_pistorm=self.on_a_pistorm(),
                               cpu=self.cpu(),
                               kickstart_version=kickstart_version)

    def _ide_reach_problems(self) -> list[str]:
        """What stops a drive for the IDE port being read to its end.

        Only what can be known before the build: behind a PiStorm with no
        Kickstart chosen, Emu68 runs the disc's own, which the build finds;
        and an install from a CD is checked against what it stages.  Any
        other system is given the driver from the samples folder, so whether
        there is one there is known now.
        """
        kickstart_version = None
        if self.on_a_pistorm():
            if not (self.kickstart_path
                    and Path(self.kickstart_path).is_file()):
                return []
            kickstart_version = kickstart.identify(
                self.kickstart_path, self.kickstart_key or None).version
        reach = ide_reach(self, kickstart_version)
        if reach is None:
            return []
        from . import presets                     # noqa: PLC0415 - circular
        carried = None if self.os_cd else (
            reach.machine.amiga_model in presets.find_ide_drivers())
        return reach.problems(carried)

    def on_a_pistorm(self) -> bool:
        """Whether the machine has a PiStorm, whatever this card carries.

        Not the same as installing Emu68: a drive for the IDE port behind a
        PiStorm carries no Emu68 and is still watched through the Pi.
        """
        from . import machines                              # noqa: PLC0415
        return (machines.Accelerator(self.accelerator or "pistorm")
                is machines.Accelerator.PISTORM)

    def chip_ram_fitted(self) -> int:
        """How much chip RAM this card is being built for, in KB."""
        return self.machine().chip_ram_fitted(self.chip_ram)

    def chosen_addons(self) -> list["bootaddon.BootAddon"]:
        """The boot-partition add-ons asked for that can actually be had.

        Filtered here rather than trusted: a saved job can name one that the
        machine it is loaded against cannot take, and writing a kernel's
        drawer onto a card it is not for is worse than leaving it out.
        """
        from . import machines                              # noqa: PLC0415
        accelerator = machines.Accelerator(self.accelerator or "pistorm")
        out = []
        for key in self.boot_addons:
            addon = bootaddon.CATALOGUE_BY_KEY.get(key)
            if addon is None:
                continue
            if addon.suits(self.machine(), accelerator=accelerator,
                           pi=self.pi(), chip_ram=self.chip_ram_fitted(),
                           emu68_tag=self.release_tag):
                out.append(addon)
        return out

    def needs_writable_boot(self) -> bool:
        """Whether the Amiga has to be able to write to the boot partition.

        An add-on installed here is finished by its own installer *on the
        Amiga*, and that installer writes to the partition it is reading from.
        Emu68 1.1 mounts it read-only unless the command line says otherwise,
        so without this the last step of the installation fails - on the
        Amiga, long after this tool has stopped watching.

        Asked here rather than set in the interface alone, so a build driven
        from the command line or a saved job gets it too.
        """
        return any(addon.writable_boot for addon in self.chosen_addons())

    def usb_socket(self) -> "machines.UsbPort | None":
        """Which USB path the Amiga is being given, or None when there is none.

        Answered from the Pi as well as from the choice: a socket the board
        has not got is no socket at all, and honouring it would put a unit
        number on the startup line that enumerates nothing.
        """
        from . import machines                              # noqa: PLC0415
        available = machines.usb_ports(self.pi())
        for port in available:
            if port.value == self.usb_port:
                return port
        return None

    def has_network_stack(self) -> bool:
        """Whether a TCP/IP stack is among the chosen packages."""
        return any(packages.CATALOGUE_BY_KEY[key].role
                   == packages.ROLE_TCP_IP_STACK
                   for key in packages.expand(self.package_keys)
                   if key in packages.CATALOGUE_BY_KEY)

    def wifi_concerns(self) -> list[str]:
        """A WiFi network was entered and nothing on the card will join it."""
        if not self.wifi_ssid or self.amiga_only:
            return []
        drivers = [p for p in packages.CATALOGUE if p.drives_wifi]
        chosen = set(packages.expand(self.package_keys))
        if not drivers or any(p.key in chosen or self._system_carries(p)
                              for p in drivers):
            return []
        return [f"A WiFi network is set but nothing on the card uses it. "
                f"Choose {' or '.join(p.label for p in drivers)}, or leave "
                f"the network empty."]

    def network_problems(self) -> list[str]:
        """What is wrong with the network settings, when they are in use."""
        if not self.has_network_stack():
            return []
        return netconf.problems(
            self.net_mode, self.net_address.strip(), self.net_netmask.strip(),
            self.net_gateway.strip(),
            (self.net_dns1.strip(), self.net_dns2.strip()),
            self.net_hostname.strip())

    def network_settings(self) -> dict[str, str]:
        """The placeholders the network settings fill in a stack's files."""
        return netconf.settings(
            self.net_mode, self.net_address.strip(), self.net_netmask.strip(),
            self.net_gateway.strip(),
            (self.net_dns1.strip(), self.net_dns2.strip()),
            self.net_hostname.strip())

    def startup_settings(self) -> dict[str, str]:
        """The startup-line placeholders the hardware fills in.

        Empty for whatever the card cannot answer, which is the point: a line
        whose placeholder has no value is not written at all.
        """
        port = self.usb_socket()
        return {} if port is None else {packages.USB_UNIT: str(port.unit)}

    def brings_a_system_from_elsewhere(self) -> bool:
        """Whether a system somebody else set up is going onto this card.

        A whole prepared image and a drive written unchanged both are one; so
        is a drive imported onto a card this build partitions, which is what
        was missed - its saved screen mode is just as much somebody else's as
        the other two, and nothing was ever done about it.
        """
        if self.mode not in FILLS_DRIVES:
            return True
        return any(p.content_hdf for p in self.amiga_partitions)

    @property
    def task(self) -> Task | None:
        """The task this job describes, or None for one no task can make."""
        if self.shape_problems():
            return None
        if self.drives_target:
            return Task.SPLIT
        for task in Task:
            if task is Task.SPLIT:
                continue
            if task.mode is not self.mode:
                continue
            if task.mode is BuildMode.FRESH and (
                    self.boot_only != (task is Task.BOOT_CARD)
                    or self.amiga_only != (task is Task.AMIGA_DRIVE)):
                continue
            if task.emu68 is not None and task.mode is not BuildMode.REWRITE \
                    and task.mode is not BuildMode.SOFTWARE \
                    and task.mode is not BuildMode.EXPORT \
                    and task.mode not in COPY_MODES \
                    and self.install_emu68 != task.emu68:
                continue
            #  The same shape as a new card; what makes it the PiMiga card is
            #  that PiMiga's system is the one it carries.
            if task in (Task.NEW_CARD, Task.PIMIGA) and \
                    (task is Task.PIMIGA) != (self.system_source == "pimiga"):
                continue
            return task
        return None

    def boot_card_part(self) -> "BuildConfig":
        """The Pi's boot card of a split build: Emu68 and its settings."""
        return dataclasses.replace(
            self, drives_target="", boot_only=True, amiga_only=False,
            install_emu68=True, amiga_partitions=[], package_keys=[],
            install_amigaos=False, os_cd="", extra_partitions=[],
            boingbag_archives=[], leave_out=[], off_desktop=[])

    def drives_part(self) -> "BuildConfig":
        """The Amiga drives of a split build, on their own target.

        The same choices as the boot card, so the drives are installed for
        the machine and the Emu68 that will run them - and with no boot
        partition, which is what an IDE port reads.
        """
        return dataclasses.replace(
            self, target=self.drives_target,
            target_is_device=self.drives_target_is_device,
            image_size=self.drives_image_size, drives_target="",
            boot_only=False, amiga_only=True, install_emu68=False,
            boot_addons=[])

    def shape_problems(self) -> list[str]:
        """What no task allows: the combinations that build a dead card.

        Checked for every mode, not only a new card's - the rules that used
        to live behind ``if self.mode is BuildMode.FRESH`` let a drive image
        be dropped by a boot-only switch nobody could see, and let a boot
        partition be made with no Emu68 on it.
        """
        problems: list[str] = []
        if self.drives_target and (self.mode is not BuildMode.FRESH
                                   or self.boot_only or self.amiga_only):
            problems.append("Only a new PiStorm card can have its drives "
                            "written somewhere else.")
        if self.mode in (BuildMode.EXPORT, BuildMode.REWRITE,
                         BuildMode.SOFTWARE,
                         BuildMode.CUSTOMISE, BuildMode.IMAGE) \
                or self.mode in COPY_MODES:
            if self.boot_only:
                problems.append("Only a new card can be Emu68 and nothing "
                                "else.")
            if self.amiga_only:
                problems.append("Only a new drive can be Amiga drives and "
                                "nothing else.")
        if self.mode is BuildMode.HDF:
            if self.boot_only:
                problems.append("A drive image needs an Amiga drive to go "
                                "into; a boot-only card has none.")
            if self.amiga_only:
                problems.append("A drive image is put on a card with a boot "
                                "partition built around it; a drives-only "
                                "card has none.")
        if self.mode in (BuildMode.FRESH, BuildMode.HDF) \
                and not self.amiga_only and not self.install_emu68 \
                and not self.output_hdf:
            problems.append("This card would have a boot partition with no "
                            "Emu68 on it, and could not start.")
        from . import machines                              # noqa: PLC0415
        if self.machine_key and self.machine().chipset \
                is machines.Chipset.NONE:
            display = self.package_screen()[1]
            if not display.uses_rtg or display.uses_native:
                problems.append(
                    "A Raspberry Pi on its own has no Amiga video, so the "
                    "only display is the Pi's HDMI (RTG).")
        return problems

    def boot_option_concerns(self) -> list[str]:
        """Emu68 settings set against what the machine and screen decide.

        The machine decides these - ``machines.boot_options`` - and they can
        still be changed by hand. Changed, they are said here, because each
        one breaks something specific that nothing on the card will explain.
        """
        if not self.install_emu68 or self.amiga_only \
                or self.mode in (BuildMode.EXPORT, BuildMode.REWRITE) \
                or self.mode in COPY_MODES:
            return []
        from . import machines                              # noqa: PLC0415
        machine = self.machine()
        _chipset, display = self.package_screen()
        wanted = machines.boot_options(machine, display)
        options = self.boot_options
        said = []
        if wanted.chip_slowdown and not options.chip_slowdown:
            said.append(f"Chip RAM slowdown is off on an "
                        f"{machine.chipset.value} machine: software that "
                        f"busy-waits on the chipset runs too fast to work.")
        if options.vbr_move and not wanted.vbr_move:
            said.append("The vector base is moved to fast RAM: games and "
                        "demos that take over the machine put their own "
                        "vectors at address 0 and will crash.")
        if options.cs_dist is not None and not options.chip_slowdown:
            said.append("The chip slowdown distance is set and the chip "
                        "slowdown is off: the distance does nothing until "
                        "the slowdown is switched on, for instance from "
                        "EmuControl.")
        return said

    def installed_package_keys(self) -> list[str]:
        """The chosen packages, and what they need, that reach the card.

        The same test the build applies when it places them: a package that
        does not suit the machine is skipped unless the user insisted on it.
        """
        chipset, display = self.package_screen()
        overruled = set(packages.expand(list(self.against_advice or ())))
        out = []
        for key in packages.expand(self.package_keys or [],
                                   self.os_release()):
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is not None and (key in overruled or package.suits(
                    chipset, display, pi=self.pi(), cpu=self.cpu(),
                    emu68_tag=self.release_tag, machine=self.machine(),
                    emu68=self.runs_emu68())):
                out.append(key)
        return out

    def config_minimums(self) -> dict[str, int]:
        """config.txt settings the chosen packages need at least this high."""
        return packages.config_minimums(self.installed_package_keys())

    def emu68_needs(self) -> list[tuple[str, tuple[int, ...]]]:
        """Chosen packages and boot add-ons that need a minimum Emu68."""
        needing = []
        for key in packages.expand(self.package_keys or [],
                                   self.os_release()):
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is not None and package.min_emu68:
                needing.append((package.label, package.min_emu68))
        for addon in self.chosen_addons():
            if addon.min_emu68:
                needing.append((addon.label, addon.min_emu68))
        return needing

    def unverified_emu68_concerns(self) -> list[str]:
        """Choices that need a newer Emu68 than the newest stable may be.

        With no release chosen the newest stable is fetched when the card is
        built, and nothing here can say which that is: every version gate
        lets such a card through. It is said, rather than guessed at.
        """
        if self.release_tag or not self.install_emu68 \
                or not self.runs_emu68():
            return []
        needing = self.emu68_needs()
        if not needing:
            return []
        names = ", ".join(f"{label} (Emu68 "
                          f"{'.'.join(str(part) for part in wanted)})"
                          for label, wanted in needing)
        return [f"No Emu68 release is chosen, so the newest stable one is "
                f"used, which may be older than {names} needs. Choose a "
                f"release to have that checked."]

    def runs_emu68(self) -> bool:
        """Whether the card runs under Emu68 - a PiStorm, not any other CPU."""
        from . import machines                              # noqa: PLC0415
        return machines.Accelerator(self.accelerator or "pistorm") \
            is machines.Accelerator.PISTORM

    def os_release(self) -> tuple[int, ...] | None:
        """The AmigaOS release this card installs, None when it is not said.

        Only what is installed here - from a CD or from floppies. A drive
        brought from elsewhere carries a release this does not know, and no
        advice is better than advice made up.
        """
        if self.os_cd and self.os_cd_release:
            return packages.os_release(self.os_cd_release)
        if self.install_amigaos and self.adf_version:
            return packages.os_release(
                amigaos.normalise_version(self.adf_version))
        return None

    def advised_against(self) -> dict[str, list[str]]:
        """Chosen packages that are a poor choice here, and why, by label."""
        chipset, display = self.package_screen()
        out: dict[str, list[str]] = {}
        chosen = packages.held_first(
            packages.expand(self.package_keys or [], self.os_release()),
            chipset, display)
        for key in chosen:
            package = packages.CATALOGUE_BY_KEY.get(key)
            if package is None:
                continue
            #  A clash is said once, on the second of the two: the first in
            #  the catalogue's order is the one it is said against.
            earlier = chosen[:chosen.index(key)]
            said = package.advice(chipset, display, release=self.os_release(),
                                  chosen=earlier, emu68=self.runs_emu68(),
                                  pi=self.pi(), cpu=self.cpu(),
                                  emu68_tag=self.release_tag or None,
                                  machine=self.machine())
            if said:
                out[package.label] = said
        return out

    def unsuited_packages(self) -> list[str]:
        """Chosen packages that cannot go on this card, and are left out.

        The build has always skipped them; the job did not say so, and a tick
        restored from a saved setup could carry one in from a machine or a
        screen it suited.
        """
        from . import machines                              # noqa: PLC0415
        if not self.package_keys:
            return []
        chipset, display = self.package_screen()
        out = []
        insisted = set(packages.expand(list(self.against_advice or [])))
        for key in packages.expand(self.package_keys, self.os_release()):
            package = packages.CATALOGUE_BY_KEY.get(key)
            if key in insisted:
                continue
            if package is not None and not package.suits(
                    chipset, display, pi=self.pi(), cpu=self.cpu(),
                    emu68_tag=self.release_tag or None,
                    machine=self.machine(), emu68=self.runs_emu68()):
                out.append(package.label)
        return out

    def wants_famios(self) -> bool:
        """Whether FamiOS is asked for, on a disc that offers it."""
        from . import amigacd                                 # noqa: PLC0415
        release = amigacd.RELEASES_BY_KEY.get(self.os_cd_release)
        if release is None:
            return amigacd.FAMIOS.key in (self.os_cd_options or [])
        return amigacd.FAMIOS.key in release.chosen(self.os_cd_options)

    def _hdf_pfs3_lacking(self) -> list[str] | None:
        """Drives of the chosen .hdf that use PFS3 with no handler to mount
        them, or None when the image cannot be read and the drive layout
        is the config's own."""
        if not self.hdf_image or not Path(self.hdf_image).is_file():
            return None
        try:
            info = inspect_hdf(self.hdf_image)
        except Exception:  # noqa: BLE001
            return None
        if info.table is None:
            return ["the image"] if info.bare_dostype is not None \
                and rdb.dostype_name(info.bare_dostype).startswith(
                    ("PFS", "PDS")) else []
        have = {f.dostype for f in info.table.filesystems}
        return [p.drive_name for p in info.table.partitions
                if rdb.dostype_name(p.dostype).startswith(("PFS", "PDS"))
                and p.dostype not in have]

    def copy_problems(self) -> list[str]:
        """What stops a backup or a restore, from the settings alone."""
        from . import backup                                # noqa: PLC0415
        problems: list[str] = []
        if not self.target:
            problems.append("No card or image selected.")
        elif not self.target_is_device and self.mode is BuildMode.BACKUP \
                and not Path(self.target).is_file():
            problems.append(f"Image not found: {self.target}")
        if self.mode is BuildMode.BACKUP:
            if self.backup_format not in backup.FORMATS:
                problems.append(f"Backups are {' or '.join(backup.FORMATS)}, "
                                f"not {self.backup_format}.")
            if not self.backup_file:
                problems.append("No file chosen to save the backup as.")
            elif self.target and Path(self.backup_file).resolve() \
                    == Path(self.target).resolve():
                problems.append("The backup cannot replace the card or image "
                                "it is made from.")
            return problems
        if not self.source_image:
            problems.append("No backup chosen to restore.")
        elif not Path(self.source_image).is_file():
            problems.append(f"Backup not found: {self.source_image}")
        elif not self.restore_skip_checksum \
                and backup.read_sidecar(self.source_image) is None:
            problems.append(
                f"There is no checksum file beside "
                f"{Path(self.source_image).name} "
                f"({backup.sidecar(self.source_image).name}), so it cannot "
                f"be checked.")
        return problems

    def amipi603_problems(self) -> list[str]:
        """What stops an AmiPi603 card: hardware, inputs, sizes."""
        problems = amipi603.config_problems(self)
        card = None
        if self.target_is_device:
            try:
                card = devices.device_size(self.target)
            except OSError:
                card = None
        elif self.target and Path(self.target).is_file():
            card = None                #  an image file takes any size
        return problems + amipi603.size_problems(
            card, self.amipi603_system_mb, self.amipi603_work_mb)

    def validate(self) -> list[str]:
        """Return a list of problems; an empty list means the config is usable."""
        if self.drives_target and not self.shape_problems():
            #  Each half is held to the rules of its own task, and the two
            #  must not be the same thing.
            problems = self.boot_card_part().validate()
            problems += [p for p in self.drives_part().validate()
                         if p not in problems]
            if self.drives_target == self.target:
                problems.append("The boot card and the Amiga drives are the "
                                "same target; they have to be two.")
            return problems
        problems: list[str] = self.shape_problems()
        if self.mode is BuildMode.AMIPI603:
            return problems + self.amipi603_problems()
        if self.mode is BuildMode.EXPORT:
            #  Nothing is written to a card here, so the target is not the
            #  question - the image to read and the folder to fill are.
            if not self.source_image:
                problems.append("No image to export drives from.")
            elif not Path(self.source_image).is_file():
                problems.append(f"Image not found: {self.source_image}")
            if not self.export_dir:
                problems.append("No folder chosen to export into.")
            if not self.export_drives:
                problems.append("No drives chosen to export.")
            return problems
        if self.mode in COPY_MODES:
            return problems + self.copy_problems()
        if self.mode is BuildMode.SOFTWARE:
            return problems + self.software_change_problems()
        if not self.target:
            problems.append("No target selected.")
        if self.mode is BuildMode.IMAGE and not self.source_image:
            problems.append("No source image selected.")
        if self.mode is BuildMode.IMAGE and self.source_image \
                and not Path(self.source_image).is_file():
            problems.append(f"Source image not found: {self.source_image}")
        if self.mode is BuildMode.CUSTOMISE and self.target \
                and not self.target_is_device \
                and not Path(self.target).is_file():
            problems.append(
                f"{self.target} does not exist: updating a card needs the "
                f"card or image that already has the boot partition.")
        if self.mode is BuildMode.REWRITE:
            if not self.rewrite_drive:
                problems.append("Choose which drive on the card to rebuild.")
            if not self.target_is_device and self.target \
                    and not Path(self.target).is_file():
                problems.append(
                    f"{self.target} does not exist: rebuilding a drive needs "
                    f"the card or image that already has it.")
            named = [p for p in self.amiga_partitions
                     if p.name.upper() == self.rewrite_drive.upper()]
            if self.rewrite_drive and len(named) != 1:
                problems.append(f"Nothing says what {self.rewrite_drive} is "
                                f"to be filled with.")
        if self.mode is BuildMode.HDF:
            if not self.hdf_image:
                problems.append("No Amiga hard disk image (.hdf) selected.")
            elif not Path(self.hdf_image).is_file():
                problems.append(f"Hard disk image not found: {self.hdf_image}")
            if self.boot_size < 64 * MIB:
                problems.append("The boot partition must be at least 64 MiB.")
        if self.kickstart_path and not Path(self.kickstart_path).is_file():
            problems.append(f"Kickstart ROM not found: {self.kickstart_path}")
        #  Only asked of a card WHDLoad is going on: the folder is set
        #  under its tick, and stays set if the tick is taken off.
        if self.whdload_kickstarts \
                and packages.chosen_with(self.package_keys, "kickstart_drawer") \
                and not Path(self.whdload_kickstarts).is_dir():
            problems.append(f"Folder of Kickstarts for WHDLoad not found: "
                            f"{self.whdload_kickstarts}")
        if self.pfs3_binary and not Path(self.pfs3_binary).is_file():
            problems.append(f"PFS3 handler not found: {self.pfs3_binary}")
        #  PFS3 is not in the ROM: a partition formatted with it does not
        #  mount unless the RDB carries the handler, and a boot drive without
        #  one does not boot.
        #  The build fetches pfs3aio when it has to, so only a machine that
        #  cannot (no cached copy, nothing to unpack the archive) is refused.
        if self.mode in (BuildMode.FRESH, BuildMode.HDF) \
                and not self.pfs3_binary and not _pfs3_fetchable():
            wanted = list(self.amiga_partitions)
            if self.mode is BuildMode.FRESH and self.expand_to_fill:
                wanted += list(self.extra_partitions or [])
            lacking = [p.name for p in wanted
                       if p.dostype.upper().startswith(("PFS", "PDS"))]
            if self.mode is BuildMode.HDF:
                from_image = self._hdf_pfs3_lacking()
                if from_image is not None:
                    lacking = from_image
            if lacking:
                problems.append(
                    f"{', '.join(lacking)} would use PFS3, and no PFS3 "
                    f"handler (pfs3aio) was found to put on the card. Choose "
                    f"FFS-INTL, or point to a pfs3aio file.")
        if self.emu68_archive and not Path(self.emu68_archive).is_file():
            problems.append(f"Emu68 archive not found: {self.emu68_archive}")
        if self.mode is BuildMode.FRESH:
            if self.boot_size < 64 * MIB and not self.output_hdf:
                problems.append("The boot partition must be at least 64 MiB.")
            if self.amiga_only and self.boot_only:
                problems.append(
                    "A card cannot be both Emu68 only and Amiga drives only.")
            if self.amiga_only and self.install_emu68:
                problems.append(
                    "Emu68 needs a boot partition, and an Amiga-drives-only "
                    "card has none.")
            if self.amiga_only and not self.amiga_partitions:
                problems.append(
                    "An Amiga-drives-only card needs at least one drive.")
            if self.boot_only and self.output_hdf:
                problems.append(
                    "A bare Amiga hard disk image is the Amiga drive on its "
                    "own, and a boot-only card is the boot partition on its "
                    "own. Choose one.")
            if not self.amiga_partitions and not self.boot_only:
                problems.append("Define at least one Amiga partition.")
            flexible = [p for p in self.amiga_partitions if p.size is None]
            if len(flexible) > 1:
                problems.append(
                    "Only one Amiga partition can be set to 'use remaining space'.")
            #  Everything has to fit the card that was asked for. Nothing
            #  checked, so a layout larger than the image was accepted and
            #  the drives were simply laid out past the end of it.
            overhead = 0 if (self.output_hdf or self.amiga_only) else (
                (DEFAULT_BOOT_START * SECTOR) + self.boot_size)
            fixed = sum(p.size or 0 for p in self.amiga_partitions)
            flexible = any(p.size is None for p in self.amiga_partitions)
            if overhead + fixed > self.image_size:
                over = overhead + fixed - self.image_size
                with_boot = ("" if (self.output_hdf or self.amiga_only) else
                             f", which with the {human_size(self.boot_size)} "
                             f"boot partition")
                problems.append(
                    f"The drives add up to {human_size(fixed)}{with_boot} is "
                    f"{human_size(over)} more than the "
                    f"{human_size(self.image_size)} asked for. Note that "
                    f"'125G' means 125 GiB; a card sold as 125 GB is "
                    f"'125GB'.")
            elif flexible and (self.image_size - overhead - fixed) < MIN_DRIVE:
                left = self.image_size - overhead - fixed
                problems.append(
                    f"The drives with a fixed size leave only "
                    f"{human_size(max(left, 0))} of the "
                    f"{human_size(self.image_size)} for the one set to use "
                    f"the remaining space, which is too small to be a drive.")
            #  A drive filled from elsewhere may still need the Workbench
            #  disks: ClassicWB's boots and asks for them, because Commodore's
            #  files cannot be given away. The content is written first and
            #  the disks fill in what it does not have, so both are allowed -
            #  but a folder to find the disks in is not optional then.
            if self.install_amigaos and not self.adf_folder:
                problems.append("No folder of Workbench disk images was given.")
            problems += self._ide_reach_problems()
            problems += self._pimiga_problems()
        if self.output_hdf:
            if self.mode is not BuildMode.FRESH:
                problems.append(
                    "An Amiga hard disk image can only be produced when building "
                    "a new drive.")
            if self.target_is_device:
                problems.append(
                    "An Amiga hard disk image must be written to a file, not to a "
                    "card.")
        for spec in self.amiga_partitions:
            if spec.content_hdf and not Path(spec.content_hdf).is_file():
                problems.append(
                    f"{spec.name}: image not found: {spec.content_hdf}")
            if spec.content_folder and not Path(spec.content_folder).is_dir():
                problems.append(
                    f"{spec.name}: folder not found: {spec.content_folder}")
            elif (spec.content_folder or spec.content_hdf) \
                    and not spec.dostype.upper().startswith(
                        ("FFS", "PFS", "PDS")):
                problems.append(
                    f"{spec.name} is set to {spec.dostype}; content can only be "
                    f"written to an FFS or PFS3 partition.")
        problems += self._software_problems()
        problems += packages.refused_pairs(self.package_keys or [])
        problems += self.choice_problems()
        problems += self.boot_options.problems()
        if self.boot_options.one_slot and self.install_emu68 \
                and self.variant != bootcfg.ONE_SLOT_VARIANT:
            problems.append(
                "One-slot mode is for the PiStorm32-lite and PiStorm16 "
                "build of Emu68; the classic PiStorm does not read it.")
        left_out = self.unsuited_packages()
        if left_out:
            problems.append(
                f"{', '.join(left_out)} cannot go on this card - not for "
                f"this machine, screen, Raspberry Pi or Emu68. Leave "
                f"{'it' if len(left_out) == 1 else 'them'} out, or choose a "
                f"setup it suits.")
        installs = (self.os_cd or self.install_amigaos) \
            and self.mode in FILLS_DRIVES
        if (self.os_cd or self.install_amigaos) and not installs:
            problems.append(
                "AmigaOS can only be installed when building a new card "
                "or rebuilding a drive.")
        if self.os_cd and installs and not Path(self.os_cd).is_file():
            problems.append(f"CD image not found: {self.os_cd}")
        if self.os_cd and installs and self.wants_famios() \
                and not self.famios_licence_accepted:
            problems.append("FamiOS needs its licence accepted.")
        if self.os_cd and installs:
            problems += self._cd_requirement_problems()
        if self.installers not in firstboot.CHOICES:
            problems.append(f"Unknown choice for when installers run: "
                            f"{self.installers}.")
        for archive in self.boingbag_archives:
            if not Path(archive).is_file():
                problems.append(f"BoingBag archive not found: {archive}")
        if self.install_amigaos:
            if not self.adf_folder:
                problems.append("No folder of Workbench ADF disks selected.")
            elif not Path(self.adf_folder).is_dir():
                problems.append(f"ADF folder not found: {self.adf_folder}")
            target = next((p for p in self.amiga_partitions if p.bootable),
                          self.amiga_partitions[0] if self.amiga_partitions else None)
            if target is not None and not target.dostype.upper().startswith(
                    ("FFS", "PFS", "PDS")):
                problems.append(
                    f"AmigaOS is installed onto {target.name}, which must use "
                    f"FFS or PFS3 (it is set to {target.dostype})."
                )
        if self.wifi_ssid and not self.wifi_password:
            problems.append("A WiFi network was given without a password.")
        problems += self.network_problems()
        #  A kernel built for a later Emu68 than the release it is laid over.
        kernel = emu68.KERNELS_BY_KEY.get(self.kernel_key)
        if kernel is not None and self.install_emu68 and self.release_tag \
                and kernel.min_release \
                and not emu68.at_least(self.release_tag, kernel.min_release):
            wanted = ".".join(str(part) for part in kernel.min_release)
            problems.append(f"The {kernel.label} kernel needs Emu68 {wanted} "
                            f"or newer, and {self.release_tag} was chosen.")
        if self.kernel_key and kernel is None:
            problems.append(f"No experimental kernel is called "
                            f"{self.kernel_key!r}.")
        elif kernel is not None and self.install_emu68 \
                and self.variant not in kernel.assets:
            problems.append(f"The {kernel.label} kernel has no build for "
                            f"this board ({self.variant}).")
        problems += [f"Unknown {what}: {key}." for what, known, keys in (
            ("software", packages.CATALOGUE_BY_KEY, self.package_keys),
            ("boot partition add-on", bootaddon.CATALOGUE_BY_KEY,
             self.boot_addons),
            ("AmigaOS release", amigacd.RELEASES_BY_KEY,
             [self.os_cd_release] if self.os_cd_release else []))
            for key in keys or [] if key not in known]
        return problems


# ---------------------------------------------------------------- helpers


class _Confined:
    """A card that can only be written between two offsets.

    Rebuilding one drive must not touch any other, and that is too important
    to rest on every writer underneath getting its arithmetic right: a write
    that strays outside the drive is refused, and the build stops, rather
    than landing in somebody's Games drive. Reading is unrestricted - the
    partition table has to be read to find the drive at all.
    """

    def __init__(self, handle, start: int, end: int, label: str):
        self._handle = handle
        self._start = start
        self._end = end
        self._label = label

    def write(self, data) -> int:
        at = self._handle.tell()
        if at < self._start or at + len(data) > self._end:
            raise RuntimeError(
                f"refused a write of {len(data)} bytes at {at}, outside "
                f"{self._label} ({self._start}-{self._end}); nothing else on "
                f"the card has been changed")
        return self._handle.write(data)

    def truncate(self, *_args) -> None:
        raise RuntimeError(f"refused to resize the card while rebuilding "
                           f"{self._label}")

    def __getattr__(self, name):
        return getattr(self._handle, name)


def _rewrite_drive(config: BuildConfig, handle, target_size: int,
                   progress: Progress) -> None:
    """Format one drive on an existing card and fill it again.

    The card's own Rigid Disk Block decides where the drive is, how big and
    which file system; the build is narrowed to that one drive and then does
    exactly what a new card's build does to it - install AmigaOS, fill it,
    add the software - against the table that is already there. Everything
    outside the drive is left byte for byte as it was, and ``_Confined``
    makes that a guarantee rather than an intention.
    """
    located = find_rdb(handle)
    if located is None:
        raise RuntimeError(f"{config.target} has no Amiga partition table, so "
                           f"there is no {config.rewrite_drive} on it")
    base, table = located
    partition = next((p for p in table.partitions
                      if p.drive_name.upper() == config.rewrite_drive.upper()),
                     None)
    if partition is None:
        names = ", ".join(p.drive_name for p in table.partitions)
        raise RuntimeError(f"{config.target} has no {config.rewrite_drive}; "
                           f"its drives are {names}")
    dostype = partition.dostype
    if not amigafs.is_ffs(dostype) and dostype not in (rdb.DOSTYPE_PFS3,
                                                       rdb.DOSTYPE_PDS3):
        raise RuntimeError(f"{partition.drive_name} is "
                           f"{rdb.dostype_name(dostype)}, and only FFS and "
                           f"PFS3 drives can be written here")
    spec = next(s for s in config.amiga_partitions
                if s.name.upper() == partition.drive_name.upper())
    if not partition.bootable and (config.install_amigaos or config.os_cd):
        raise RuntimeError(f"{partition.drive_name} is not the drive the "
                           f"Amiga boots from, so AmigaOS cannot be "
                           f"installed onto it")
    #  What the card says the drive is, not what anything else assumed.
    spec = dataclasses.replace(
        spec, name=partition.drive_name, bootable=partition.bootable,
        size=partition.size_bytes(table.geometry),
        dostype=rdb.dostype_name(dostype))
    held = _BUILD_SOFTWARE.get()
    if held is not None:
        held["homes"] = software_homes(config)
    config = dataclasses.replace(config, amiga_partitions=[spec])
    if not partition.bootable and not spec.software:
        #  Software goes on the drive the machine boots from, or one chosen
        #  to keep it; on any other it would be an install nothing starts.
        config = dataclasses.replace(config, package_keys=[])

    start = partition.byte_offset(table.geometry, base)
    end = start + partition.size_bytes(table.geometry)
    label = spec.volume_name or partition.drive_name
    progress.step(f"Rebuilding {partition.drive_name} on the card")
    progress.log(f"Only {partition.drive_name} is written: "
                 f"{human_size(end - start)} at byte {start}, "
                 f"{rdb.dostype_name(dostype)}. The partition table, the "
                 f"boot partition and every other drive are left as they are.")
    confined = _Confined(handle, start, end, partition.drive_name)
    #  The file system's first blocks are cleared, so nothing below takes the
    #  drive for one that is already formatted and leaves it alone.
    confined.seek(start)
    confined.write(b"\0" * min(64 * 1024, end - start))
    amiga = mbr.MbrPartition(0, 0x00, mbr.TYPE_AMIGA, base // SECTOR,
                             (target_size - base) // SECTOR)
    if config.install_amigaos and not _boot_drive_is_filled(config):
        _install_amigaos(config, confined, amiga, table, progress)
    if _fills(spec):
        _check_the_system_can_boot(config, progress)
        _install_content(config, confined, amiga, table, progress)
    _format_empty_partitions(config, confined, amiga, table, progress)
    if partition.bootable and config.patch_display \
            and config.brings_a_system_from_elsewhere():
        progress.step("Adapting the display setup on the drive")
        postwrite.adapt_display(confined, base, table, config.rtg_display,
                                progress)
    progress.log(f'{partition.drive_name} rebuilt as "{label}"')


# ------------------------------------------------------- change software


@dataclasses.dataclass
class SoftwareCard:
    """What reading a card says about changing its software.

    ``refusal`` is empty when software can be added and taken off; otherwise
    it says why not.  ``record`` is what the imager installed, which is shown
    whatever the refusal.
    """

    drive: str = ""
    filesystem: str = ""
    start: int = 0
    end: int = 0
    blocks: int = 0
    reserved: int = 2
    record: installed_record.InstalledSet = dataclasses.field(
        default_factory=installed_record.InstalledSet)
    old_text: str = ""
    boot_script: str = ""
    refusal: str = ""

    @property
    def have(self) -> list[str]:
        return self.record.keys

    @property
    def writable(self) -> bool:
        return not self.refusal


def inspect_software_card(config: BuildConfig, handle=None) -> SoftwareCard:
    """Read the card, and nothing else, to see what it holds and whether its
    software can be changed in place."""
    if handle is None:
        with open(config.target, "rb") as own:
            return inspect_software_card(config, own)
    card = SoftwareCard()
    located = find_rdb(handle)
    if located is None:
        card.refusal = (f"{config.target} has no Amiga partition table, so "
                        f"there is no drive to change.")
        return card
    base, table = located
    wanted = config.software_drive.upper()
    partition = next((p for p in table.partitions
                      if (p.drive_name.upper() == wanted if wanted
                          else p.bootable)), None)
    if partition is None:
        names = ", ".join(p.drive_name for p in table.partitions)
        card.refusal = (f"No drive called {config.software_drive} on the card; "
                        f"its drives are {names}." if wanted else
                        "The card has no drive the Amiga boots from.")
        return card
    geometry = table.geometry
    card.drive = partition.drive_name
    card.filesystem = rdb.dostype_name(partition.dostype)
    card.start = partition.byte_offset(geometry, base)
    card.end = card.start + partition.size_bytes(geometry)
    card.blocks = partition.blocks(geometry)
    card.reserved = partition.reserved_blocks
    try:
        if partition.dostype in (rdb.DOSTYPE_PFS3, rdb.DOSTYPE_PDS3):
            volume = pfs3.Pfs3Volume(handle, card.start)
            card.refusal = ("PFS3 drives cannot be changed in place yet; "
                            "use Rebuild.")
        else:
            volume = amigafs.Volume(handle, card.start, card.blocks,
                                    card.reserved)
            if not amigafs.can_change_in_place(partition.dostype):
                card.refusal = (f"{card.drive} is {card.filesystem}; only "
                                f"plain FFS drives can be changed in place.")
            elif partition.sectors_per_block != 1:
                card.refusal = (f"{card.drive} does not use 512-byte blocks, "
                                f"so it cannot be changed in place.")
        entry = volume.find(installed_record.MANIFEST_PATH)
        if entry is not None and not entry.is_dir:
            card.old_text = volume.read_file(entry).decode("latin-1")
            card.record = installed_record.parse(card.old_text)
        sequence = volume.find("S/Startup-Sequence")
        if sequence is not None and not sequence.is_dir:
            card.boot_script = volume.read_file(sequence).decode("latin-1")
        if not card.refusal:
            if volume.find("S") is None:
                card.refusal = f"{card.drive} has no S: drawer."
            elif not partition.bootable:
                card.refusal = (f"{card.drive} is not the drive the Amiga "
                                f"boots from; software is kept on that one.")
            elif not card.record.present:
                card.refusal = ("This card has no record of what the imager "
                                "installed, so nothing on it can be told "
                                "from your own files. Use Rebuild.")
            elif card.record.legacy:
                card.refusal = ("This card was built by an older imager whose "
                                "record cannot say which files are which. "
                                "Use Rebuild.")
    except (amigafs.AmigaFsError, pfs3.Pfs3Error) as error:
        card.refusal = card.refusal or f"{card.drive} could not be read: {error}"
    return card


def software_plan(config: BuildConfig, card: SoftwareCard
                  ) -> "software_changes.Changes":
    """What would be added and taken off, checked against what is there."""
    changes = software_changes.plan_changes(
        list(config.package_keys), list(config.software_remove), card.have,
        _needs_the_boot_script())
    if card.refusal:
        changes.problems.insert(0, card.refusal)
    return changes


def _carried_text(card: SoftwareCard) -> list[str]:
    """Sections of the old readable record that are not about packages the
    record tracks - software kept on another drive, and the like."""
    head = card.old_text.split(installed_record.MARK)[0]
    tracked = {p.label for p in card.record.packages.values()}
    kept: list[str] = []
    for block in head.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines or not lines[0].startswith("; "):
            continue
        label = lines[0][2:].strip()
        if label in tracked or lines[0].startswith(
                ("; What the", "; These lines", "; Left on", "; Below,",
                 "; AmigaOS has no")):
            continue
        if all(line.startswith(";") for line in lines) and not any(
                "(on " in line for line in lines):
            continue
        kept += ["", *lines]
    return kept


def _run_software(config: BuildConfig, progress: Progress) -> None:
    """Add and take off software on a built card, file by file."""
    if config.cache_root:
        emu68.use_cache(config.cache_root)
    problems = config.validate()
    if problems:
        raise RuntimeError("; ".join(problems))
    progress.step("Reading the card")
    card = inspect_software_card(config)
    changes = software_plan(config, card)
    if changes.problems:
        raise RuntimeError(" ".join(changes.problems))
    for note in changes.notes:
        progress.log(f"NOTE: {note}")
    progress.log("NOTE: whether the software suits the card's machine is not "
                 "checked here.")
    if changes.empty:
        progress.log("Nothing to change.")
        progress.step("Done")
        return
    install = changes.adds + changes.also
    workdir = Path(tempfile.mkdtemp(prefix="pistorm-imager-"))
    scratch = _BUILD_SCRATCH.set(workdir)
    held = _BUILD_SOFTWARE.set({})
    try:
        #  Fetched before the card is claimed, so a download that fails
        #  leaves it exactly as it was.
        run = dataclasses.replace(config, package_keys=install,
                                  amiga_partitions=[], install_emu68=False)
        resolved = None
        if install:
            resolved = _software(run, progress)
            if _homes(run):
                raise RuntimeError("Software kept on another drive cannot be "
                                   "added in place; use Rebuild.")
        if config.target_is_device:
            devices.claim_for_writing(config.target, progress.log)
        with _open_target(config) as handle:
            #  Read again now the card is claimed: what was read before it
            #  was unmounted may have been stale.
            fresh = inspect_software_card(config, handle)
            if (fresh.refusal != card.refusal or fresh.old_text != card.old_text
                    or fresh.boot_script != card.boot_script):
                raise RuntimeError("The card changed while it was being "
                                   "claimed; nothing was written. Try again.")
            shadowed = None
            if config.target_is_device and config.verify_write:
                handle = shadowed = readback.TrackedHandle(
                    handle, emu68.cache_dir())
            try:
                _change_software(config, run, card, changes, resolved, handle,
                                 progress)
            finally:
                if shadowed is not None:
                    shadowed.discard()
        progress.fraction(1.0)
        progress.step("Done")
    finally:
        _BUILD_SCRATCH.reset(scratch)
        _BUILD_SOFTWARE.reset(held)
        shutil.rmtree(workdir, ignore_errors=True)


def _change_software(config: BuildConfig, run: BuildConfig,
                     card: SoftwareCard, changes, resolved, handle,
                     progress: Progress) -> None:
    confined = _Confined(handle, card.start, card.end, card.drive)
    path = emu68.cache_dir() / f"software-journal-{os.getpid()}.bin"
    try:
        saved = journal.Journal(confined, path, (card.start, card.end))
    except OSError as error:
        raise RuntimeError(f"Nothing was changed: the card's original "
                           f"blocks cannot be kept ({error}).") from error
    try:
        writer = amigafs.ExistingWriter.open(saved, card.start, card.blocks,
                                             card.reserved)
        was_free = bytes(writer._free)
        start, end = card.start, card.end
        saved.skip = lambda at: (start <= at < end
                                 and was_free[(at - start) // 512] == 1)
        progress.log(f"Only {card.drive} is written, and the blocks it holds "
                     f"now are saved first, in {path}.")
        _make_the_changes(config, run, card, changes, resolved, writer,
                          progress)
        writer.close()
        try:
            handle.flush()
        except OSError:
            pass
    except BaseException as error:
        try:
            put_back = saved.revert()
            progress.log(f"The change failed ({error}); {put_back} block(s) "
                         f"were put back and the card is as it was.")
        except OSError as undo:
            progress.log(f"The change failed ({error}) and could not be "
                         f"undone ({undo}); the saved blocks are in {path}.")
            raise
        try:
            _finish_writes(config, handle, progress)
        except Exception as check:                          # noqa: BLE001
            progress.log(f"Reading the card back after the undo: {check}")
        saved.discard()
        raise
    _finish_writes(config, handle, progress)
    saved.discard()
    if config.target_is_device:
        subprocess.run(["sync"], check=False)
        devices.reread_partition_table(config.target, progress.log)


def _make_the_changes(config: BuildConfig, run: BuildConfig,
                      card: SoftwareCard, changes, resolved, writer,
                      progress: Progress) -> None:
    record = card.record
    leaving = set(changes.removes)
    kept: list[tuple[str, str, str]] = []
    for key in changes.removes:
        package = record.packages[key]
        others = [p for k, p in record.packages.items() if k not in leaving]
        progress.step(f"Removing {package.label or key}")
        try:
            report = software_changes.remove_package(writer, package, others)
        except (amigafs.AmigaFsError, OSError) as error:
            progress.log(f"  WARNING: {package.label or key} could not be "
                         f"fully removed ({error}); the rest goes on.")
            leaving.discard(key)
            continue
        progress.log(f"  {len(report.removed)} file(s) removed"
                     + (f", {len(report.gone)} already gone" if report.gone
                        else ""))
        for where, why in report.kept:
            progress.log(f"  kept {where}: {why}")
            kept.append((package.label or key, where, why))
        if report.startup_note:
            progress.log(f"  {report.startup_note}")
            kept.append((package.label or key, "S:User-Startup",
                         report.startup_note))
    remaining = [p for k, p in record.packages.items() if k not in leaving]

    added: list[installed_record.InstalledPackage] = []
    if resolved is not None:
        added = _add_software(run, card, resolved, writer, progress)
    progress.step("Writing the record of what is installed")
    old = {p.key: p for p in remaining}
    for package in added:
        old[package.key] = package
    software_changes.write_record(writer, list(old.values()), kept,
                                  carried=_carried_text(card))


def _add_software(run: BuildConfig, card: SoftwareCard, resolved, writer,
                  progress: Progress) -> list[installed_record.InstalledPackage]:
    have = set(card.have)
    credit = dict(resolved.credit)
    pairs = [pair for pair in resolved.resolved
             if credit.get(pair, "") not in have]
    pairs = _layered_first(pairs, credit)
    fixer = _make_fixer(run, progress)
    pairs = _drop_what_needs_the_boot_script(pairs, run, fixer, progress)
    _refuse_other_processors(credit, fixer, progress)
    beaten = _settle_clashes(pairs, credit, fixer, progress)
    pairs = [p for p in pairs if p not in beaten]
    needed = 0
    for source, _destination in pairs:
        found = Path(source)
        needed += (found.stat().st_size if found.is_file()
                   else amigaos.tree_size(found)[0])
    if needed > writer.free_bytes * 0.95:
        raise RuntimeError(f"The software needs {human_size(needed)} and "
                           f"{card.drive} has {human_size(writer.free_bytes)} "
                           f"free.")
    progress.step("Adding the software you chose")
    spec = AmigaPartitionSpec(name=card.drive, bootable=True,
                              overlays=list(pairs))
    landings = Landings()
    _apply_overlays(writer, spec, fixer, progress, landings)
    borrowed = _scratch("pistorm-drawer-icon-")
    if amigaos.drawer_icons_from_volume(writer, borrowed):
        wanted = []
        for _source, destination in pairs:
            path = str(destination).strip("/")
            while path:
                if path not in wanted:
                    wanted.append(path)
                path = path.rpartition("/")[0]
        amigaos.ensure_drawer_icons(writer, wanted, [borrowed], progress)
    with_files = {credit.get(pair, "") for pair, (written, _made)
                  in landings.items() if written}
    blocks = [(key, lines) for key, lines in
              _startup_blocks(run, card.boot_script, progress, credit,
                              keys=[k for k in packages.expand(run.package_keys)
                                    if k not in have and k in with_files])]
    software_changes.add_startup(
        writer, blocks, _fail_level_for_user_startup(card.boot_script))
    for key in run.package_keys:
        if key not in have and key not in with_files:
            progress.log(f"  WARNING: nothing of "
                         f"{packages.CATALOGUE_BY_KEY[key].label} was "
                         f"written: every file was already on the card.")
    listed = [path for package in card.record.packages.values()
              for path in package.files]
    return _package_records(run, pairs, credit, landings, writer, blocks,
                            elsewhere=listed)


def _target_size(config: BuildConfig) -> int:
    if config.target_is_device:
        return devices.device_size(config.target)
    path = Path(config.target)
    if path.exists() and config.mode is not BuildMode.FRESH:
        return path.stat().st_size
    return config.image_size


def _open_target(config: BuildConfig, create_size: int | None = None):
    """Open the destination for read/write, creating an image file if needed."""
    path = Path(config.target)
    if not config.target_is_device:
        if create_size is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb") as handle:
                handle.truncate(create_size)
        elif not path.exists():
            raise FileNotFoundError(f"{path} does not exist")
    #  Buffered on purpose: a raw (buffering=0) file object may legally write
    #  fewer bytes than asked for, which would silently truncate a card write.
    return open(path, "r+b")


def _find_boot_partition(parts: list[mbr.MbrPartition]) -> mbr.MbrPartition:
    for part in parts:
        if part.type_id in (mbr.TYPE_FAT32_CHS, mbr.TYPE_FAT32_LBA) and not part.empty:
            return part
    #  Some images use a plain FAT16 id for a small boot partition.
    for part in parts:
        if part.type_id in (0x01, 0x04, 0x06, 0x0E) and not part.empty:
            return part
    raise RuntimeError("no FAT boot partition found in the partition table")


def _find_amiga_partition(parts: list[mbr.MbrPartition]) -> mbr.MbrPartition | None:
    for part in parts:
        if part.type_id == mbr.TYPE_AMIGA and not part.empty:
            return part
    return None


def describe_target(config: BuildConfig) -> str:
    """A human summary of what the target looks like right now."""
    try:
        size = _target_size(config)
    except OSError as error:
        return f"Cannot read target: {error}"
    lines = [f"Target: {config.target} ({human_size(size)})"]
    try:
        with open(config.target, "rb") as handle:
            parts = mbr.read_table(handle)
            lines.append("Existing partitions:")
            lines.append(mbr.describe(parts))
            amiga = _find_amiga_partition(parts)
            if amiga:
                try:
                    table = rdb.Rdb.read(handle, amiga.start_bytes)
                    lines.append("Amiga RDB:")
                    lines.append(table.describe())
                except ValueError as error:
                    lines.append(f"Amiga partition present but no usable RDB ({error})")
    except (OSError, ValueError) as error:
        lines.append(f"(no partition table: {error})")
        try:
            with open(config.target, "rb") as handle:
                table = rdb.Rdb.read(handle, 0)
            lines.append("This looks like an Amiga hard disk image (RDB at block 0):")
            lines.append(table.describe())
        except (OSError, ValueError):
            pass
    return "\n".join(lines)


# ------------------------------------------------------------ build stages


def _check_newest_stable(config: BuildConfig, releases):
    """The newest stable Emu68, refused if a chosen package needs a newer one."""
    match = next((r for r in releases
                  if not r.prerelease and emu68.has_variant(r, config.variant)),
                 None)
    if match is None:
        raise RuntimeError("no stable Emu68 release found for this board")
    for label, wanted in config.emu68_needs():
        if not emu68.at_least(match.tag, wanted):
            raise RuntimeError(
                f"{label} needs Emu68 "
                f"{'.'.join(str(part) for part in wanted)} or newer, "
                f"and the newest stable release is {match.tag}. "
                f"Choose a newer release.")
    return match


def _check_emu68_before_writing(config: BuildConfig) -> None:
    """Refuse an Emu68 that is too old before the card is touched.

    Only the unpinned case needs the network: the newest stable release is
    not known until it is asked for.
    """
    if (config.release_tag or config.emu68_prepared_dir
            or config.emu68_archive or not config.install_emu68
            or config.mode is BuildMode.REWRITE or not config.emu68_needs()):
        return
    _check_newest_stable(config, emu68.fetch_releases())


def _pfs3_fetchable() -> bool:
    from . import presets                                     # noqa: PLC0415
    return presets.cached_pfs3_handler() is not None or pfs3_fetch_possible()


def _image_lacks_pfs3(config: BuildConfig) -> bool:
    """Whether the extra PFS3 drives to add to a prepared image have no
    handler in that image's own RDB."""
    wanted = {rdb.parse_dostype(s.dostype) for s in config.extra_partitions or []
              if s.dostype.upper().startswith(("PFS", "PDS"))}
    if not config.expand_to_fill or not wanted or not config.source_image:
        return False
    try:
        with open(config.source_image, "rb") as handle:
            located = find_rdb(handle)
    except OSError:
        return False
    if located is None:
        return False
    return bool(wanted - {f.dostype for f in located[1].filesystems})


def _pfs3_lacking(config: BuildConfig) -> bool:
    """Whether the card being built has PFS3 drives and no handler for them."""
    if config.pfs3_binary or config.boot_only:
        return False
    if config.mode is BuildMode.IMAGE:
        return _image_lacks_pfs3(config)
    if config.mode not in (BuildMode.FRESH, BuildMode.HDF):
        return False
    if config.mode is BuildMode.HDF:
        return bool(config._hdf_pfs3_lacking())  # noqa: SLF001
    wanted = list(config.amiga_partitions)
    if config.expand_to_fill:
        wanted += list(config.extra_partitions or [])
    return any(p.dostype.upper().startswith(("PFS", "PDS")) for p in wanted)


def pfs3_fetch_possible() -> bool:
    """Whether a missing PFS3 handler can be fetched: Aminet's archives are
    LhA, so an unpacker has to be installed."""
    return packages._extractor() is not None  # noqa: SLF001


def ensure_pfs3_handler(config: BuildConfig, progress: Progress) -> None:
    """Give a card that needs a PFS3 handler one, before it is touched.

    A handler cached by an earlier build is used as it is; otherwise pfs3aio
    is fetched from Aminet. Fails with a clear error when that cannot be done.
    """
    if not _pfs3_lacking(config):
        return
    from . import presets                                     # noqa: PLC0415
    cached = presets.cached_pfs3_handler()
    config.pfs3_binary = str(cached if cached is not None
                             else presets.fetch_pfs3_handler(progress))


def _prepare_emu68(config: BuildConfig, workdir: Path,
                   progress: Progress) -> tuple[list[Path], Path]:
    """Get the Emu68 files, adding Raspberry Pi firmware if the release omits it.

    ``emu68_prepared_dir`` short-circuits the download.  The GUI uses it so that
    all network access happens as the ordinary user before the privileged writer
    starts: the half that runs as root then only touches the card.
    """
    if config.emu68_prepared_dir:
        root = Path(config.emu68_prepared_dir)
        files = sorted(p for p in root.rglob("*") if p.is_file())
        if not files:
            raise RuntimeError(f"no Emu68 files found in {root}")
        progress.log(f"Using {len(files)} prepared Emu68 files from {root}")
        return files, root

    unpacked = workdir / "emu68"
    if config.emu68_archive:
        archive = Path(config.emu68_archive)
        progress.log(f"Using local Emu68 archive {archive.name}")
    else:
        progress.step("Fetching the Emu68 release")
        releases = emu68.fetch_releases()
        if config.release_tag:
            match = next((r for r in releases if r.tag == config.release_tag), None)
            if match is None:
                raise RuntimeError(f"release {config.release_tag} not found")
        else:
            match = _check_newest_stable(config, releases)
        progress.log(f"Emu68 {match.display()} for "
                     f"{emu68.VARIANTS_BY_KEY[config.variant].label}")
        #  So that whatever else ships with a release - the RTG driver, today -
        #  is taken from the same release the card is about to boot.
        emu68.use_release(match)
        archive = emu68.get_release_archive(match, config.variant, progress)

    progress.step("Unpacking Emu68")
    files = emu68.extract(archive, unpacked, progress)
    if emu68.needs_firmware(files):
        progress.step("Downloading Raspberry Pi boot firmware")
        progress.log("This Emu68 release does not bundle the Raspberry Pi firmware.")
        files += emu68.fetch_firmware(unpacked, progress)
    if config.kernel_key:
        files = _install_chosen_kernel(config, files, unpacked, progress)
    return files, unpacked


def _install_chosen_kernel(config: BuildConfig, files: list[Path],
                           unpacked: Path, progress: Progress) -> list[Path]:
    """Lay a kernel from a fork over the release that supplies the rest.

    Everything else on the boot partition - the firmware, the device tree, the
    overlays and config.txt - still comes from the official release, which is
    why this is a kernel rather than a release of its own.
    """
    kernel = emu68.KERNELS_BY_KEY.get(config.kernel_key)
    if kernel is None:
        progress.log(f"WARNING: no kernel called {config.kernel_key!r} is "
                     f"known, so the release's own kernel is being used")
        return files
    if config.variant not in kernel.assets:
        #  Refused rather than substituted: writing the wrong board's kernel
        #  produces a card that does not boot at all.
        raise RuntimeError(
            f"{kernel.label} has no build for "
            f"{emu68.VARIANTS_BY_KEY[config.variant].label}")
    progress.step("Installing the chosen Emu68 kernel")
    before = next((emu68.kernel_version(p) for p in files
                   if emu68.kernel_name([p]) == p.name), "")
    files = emu68.install_kernel(kernel, config.variant, files, unpacked,
                                 progress)
    after = next((emu68.kernel_version(p) for p in files
                  if emu68.kernel_name([p]) == p.name), "")
    #  The two halves of the boot partition can be different ages, and which
    #  is older is worth saying rather than leaving to be discovered.
    if before and after and before != after:
        progress.log(f"The rest of the boot partition comes from {before}, "
                     f"and the kernel is {after}")
    return files


def _make_boot_filesystem(size: int, workdir: Path, progress: Progress) -> Path:
    """Create and format a FAT32 image of ``size`` bytes as a plain file."""
    require_tool("mkfs.vfat", "dosfstools")
    boot = workdir / "boot.img"
    with open(boot, "wb") as handle:
        handle.truncate(size)
    run(["mkfs.vfat", "-F", "32", "-n", "EMU68BOOT", str(boot)], log=progress.log)
    return boot


def _card_overlays(fs: Fat32) -> frozenset[str]:
    """The device tree overlays already on a card, for a build that keeps them.

    Updating a card without reinstalling Emu68 leaves the kernel where it is,
    so which era of settings that kernel reads has to be asked of the card
    rather than of a release that is not being downloaded.
    """
    try:
        return emu68.overlays_in(entry.name for entry in fs.listdir("overlays"))
    except Exception:                        # noqa: BLE001 - no overlays there
        return frozenset()


def _check_overlay_parameters(options: bootcfg.BootOptions,
                              emu68_files: list[Path],
                              overlays: frozenset[str], sd_overlay: str,
                              progress: Progress) -> None:
    """Check every overlay parameter against the overlay that has to accept it.

    A parameter spelled wrongly is not refused by anything: the firmware
    passes it on, the overlay ignores it, and the card boots without the
    setting and without a word about it.  Each overlay lists the names it
    answers to inside itself, so the spelling can be checked against the file
    that will be asked to honour it instead of against anybody's memory.
    """
    for name, params in options.overlay_lines(overlays, sd_overlay):
        path = emu68.overlay_path(emu68_files, name)
        if path is None:
            continue
        accepted = emu68.overlay_parameters(path)
        if not accepted:                     # unreadable: cannot check
            continue
        for param in params:
            key = param.split("=", 1)[0]
            if key not in accepted:
                progress.log(
                    f"WARNING: the {name} overlay in this Emu68 release does "
                    f"not take a {key!r} parameter, so that setting would do "
                    f"nothing; it is written anyway, unchanged")


def _populate_boot(fs: Fat32, config: BuildConfig, emu68_files: list[Path],
                   emu68_root: Path | None, progress: Progress) -> None:
    """Write Emu68, the Kickstart and the configuration onto the boot partition."""
    options = dataclasses.replace(config.boot_options)

    #  An add-on that is finished by its own installer on the Amiga needs to
    #  be able to write to the partition it was installed onto. The interface
    #  shows this switch on and held there while such an add-on is chosen; it
    #  is applied here as well so a build from the command line or a saved job
    #  cannot go out without it.
    if config.needs_writable_boot() and not options.sd_unit0_rw:
        options.sd_unit0_rw = True
        progress.log("The boot partition is made writable from the Amiga, "
                     "which the add-on's own installer needs")

    if emu68_files:
        progress.step("Copying Emu68 to the boot partition")
        template: bootcfg.ConfigTxt | None = None
        payload = [p for p in emu68_files if p.name != "config.txt"]
        for index, path in enumerate(emu68_files, start=1):
            progress.check_cancelled()
            relative = path.relative_to(emu68_root) if emu68_root else Path(path.name)
            if path.name == "config.txt":
                template = bootcfg.ConfigTxt.load(path)
                continue
            fs.write_file(str(relative).replace(os.sep, "/"), path)
            progress.log(f"  {relative}")
            progress.fraction(index / max(1, len(emu68_files)))
        kernel = emu68.kernel_name(payload)
        if kernel and not options.kernel:
            options.kernel = kernel
    else:
        template = None

    if template is None:
        #  Updating an existing card without reinstalling Emu68: edit in place.
        try:
            template = bootcfg.ConfigTxt(fs.read_bytes("config.txt").decode(
                "utf-8", errors="replace"))
            progress.log("Editing the config.txt already on the card")
        except Exception:  # noqa: BLE001 - a missing/unreadable file is fine
            template = bootcfg.ConfigTxt("# Written by PiStorm Imager\n")

    if config.kickstart_path:
        progress.step("Installing the Kickstart ROM")
        info = kickstart.identify(config.kickstart_path, config.kickstart_key or None)
        progress.log(f"{info.name}" + (f" ({info.note})" if info.note else ""))
        if info.aga is False:
            progress.log("WARNING: this is not an AGA (A1200) Kickstart. "
                         "Emu68 expects an A1200 ROM.")
        data = kickstart.prepare(info, config.kickstart_key or None)
        fs.write_bytes(config.kickstart_name, data)
        options.kickstart_file = config.kickstart_name

    progress.step("Writing the boot configuration")
    #  Which of the two eras of Emu68 settings this card is being written for.
    #  Asked of the release itself rather than of its version: Emu68 1.1 moved
    #  several settings out of cmdline.txt into device tree overlays and took
    #  the old words out of the kernel, and a build can be made from a local
    #  zip or an unpacked folder that carries no version for anything to read.
    overlays = emu68.overlays_in(emu68_files) if emu68_files else _card_overlays(fs)
    sd_overlay = bootcfg.sd_overlay_for(config.pi_model)
    if overlays:
        _check_overlay_parameters(options, emu68_files, overlays, sd_overlay,
                                  progress)
    #  Some settings have no older spelling to fall back on, so an older Emu68
    #  cannot be told about them at all. Said plainly here: a setting that was
    #  asked for and cannot be honoured must not look as though it took.
    for description in options.unsupported(overlays):
        progress.log(f"WARNING: this Emu68 release has no overlay for "
                     f"{description}, so that setting is not on this card; "
                     f"Emu68 1.1 or later is needed for it")

    options.apply_config(template, overlays=overlays, sd_overlay=sd_overlay,
                         pi_model=config.pi().value)
    for setting, smallest in config.config_minimums().items():
        current = template.get(setting)
        try:
            enough = current is not None and int(current) >= smallest
        except ValueError:
            enough = False
        if not enough:
            template.set(setting, str(smallest))
            progress.log(f"config.txt: {setting}={smallest}, which a chosen "
                         f"package needs at least")
    fs.write_bytes("config.txt", template.to_bytes())
    progress.log("config.txt written")
    for name, params in options.overlay_lines(overlays, sd_overlay):
        progress.log("config.txt: dtoverlay=" + ",".join([name, *params]))

    cmdline = options.cmdline(overlays=overlays, sd_overlay=sd_overlay)
    if cmdline:
        fs.write_bytes("cmdline.txt", (cmdline + "\n").encode("utf-8"))
        progress.log(f"cmdline.txt: {cmdline}")
    elif fs.exists("cmdline.txt"):
        fs.remove("cmdline.txt")

    if config.wifi_ssid:
        conf = bootcfg.wifi_config(config.wifi_ssid, config.wifi_password,
                                   config.wifi_country)
        fs.write_bytes("wpa_supplicant.conf", conf.encode("utf-8"))
        progress.log(f"WiFi configured for network {config.wifi_ssid!r}")

    for extra in config.extra_boot_files:
        path = Path(extra)
        if path.is_file():
            fs.write_file(path.name, path)
            progress.log(f"Extra file: {path.name}")

    _install_boot_addons(fs, config, progress)

    fs.flush()


def _install_boot_addons(fs: Fat32, config: BuildConfig,
                         progress: Progress) -> None:
    """Put the chosen boot-partition add-ons onto the card.

    Last, and after config.txt has been written, because the first thing an
    add-on does is take a copy of it - and a backup made before this build
    had finished writing the file would be a copy of somebody else's card.
    """
    addons = config.chosen_addons()
    if not addons:
        return
    for addon in addons:
        progress.step(f"Installing {addon.label} onto the boot partition")
        archive = bootaddon.find_archive(addon)
        if archive is None:
            #  Not fatal. The card is a perfectly good card without it, and
            #  stopping a build that has already partitioned and filled a
            #  drive because an optional extra was not to hand would be a
            #  poor trade.
            progress.log(
                f"  {addon.label} was not found. Download it from "
                f"{addon.home} and put the archive in "
                f"{packages.cache_dir()}, then build again. Left out.")
            continue
        progress.log(f"  from {archive.name} "
                     f"({human_size(archive.stat().st_size)})")
        unpacked = packages.unpack(archive, progress)
        if unpacked is None:
            progress.log(f"  {addon.label}: the archive could not be "
                         f"unpacked, so it is left out")
            continue
        try:
            bootaddon.install(fs, addon, unpacked, progress)
        except ValueError as error:
            progress.log(f"  {error}")
            continue
        progress.log(f"  {addon.label} is on the boot partition. Finish it on "
                     f"the Amiga: open the boot partition, open the "
                     f"{addon.drawer} drawer, double-click Install, then "
                     f"power the machine off and on.")


def _build_rdb(config: BuildConfig, partition_blocks: int,
               progress: Progress) -> rdb.Rdb:
    """Lay out the Amiga partitions inside the 0x76 partition."""
    geometry = rdb.Geometry()
    specs = []
    for spec in config.amiga_partitions:
        specs.append((spec.name, spec.size, rdb.parse_dostype(spec.dostype)))
    parts = rdb.layout(geometry, partition_blocks, specs,
                       reserved_blocks=RDB_RESERVED_BLOCKS)
    for part, spec in zip(parts, config.amiga_partitions):
        part.bootable = spec.bootable
        part.boot_priority = spec.boot_priority

    filesystems = _filesystem_drivers(config, parts, progress)

    table = rdb.Rdb(
        geometry=geometry,
        partitions=parts,
        filesystems=filesystems,
        cylinders=geometry.cylinders_for(partition_blocks),
        rdb_blocks_hi=RDB_RESERVED_BLOCKS - 1,
    )
    return table


VERSION_STRING = re.compile(rb"\$VER:[^\x00]{0,60}?(\d+)\.(\d+)")


def handler_version(binary: bytes) -> int:
    """Read a file system handler's version from its embedded $VER: string.

    The RDB records a version so AmigaOS can tell one handler from another;
    embedding a handler as version 0.0 would let any other copy on the system
    take precedence over it.
    """
    match = VERSION_STRING.search(binary)
    if match is None:
        return 0
    major, minor = int(match.group(1)), int(match.group(2))
    return (major << 16) | minor


def _filesystem_drivers(config: BuildConfig, parts: list[rdb.Partition],
                        progress: Progress) -> list[rdb.FileSystem]:
    """Work out which file system handlers to embed in the RDB we are writing.

    ``pfs3_binary`` may be a plain handler file, or another RDB image (an .hdf,
    or a card) to lift the handlers out of - which is convenient, because a
    ready-made image such as an HstWB install already carries a matching PFS3.
    """
    if not config.pfs3_binary:
        return []
    path = Path(config.pfs3_binary)
    needed = {p.dostype for p in parts}
    #  The donor may be a bare .hdf or a whole card image such as a PiMiga
    #  download; either way we only want the handlers out of its RDB.
    with open(path, "rb") as handle:
        located = find_rdb(handle)
        donor = located[1] if located else None
    if donor is not None and donor.filesystems:
        chosen = [fs for fs in donor.filesystems if fs.dostype in needed] \
            or donor.filesystems
        for fs in chosen:
            progress.log(f"Taking the {rdb.dostype_name(fs.dostype)} handler "
                         f"({len(fs.seglist)} bytes) from {path.name}")
        return chosen
    if donor is not None:
        progress.log(f"{path.name} has an RDB but no file system handlers in it")
        return []

    binary = path.read_bytes()
    version = handler_version(binary)
    wanted = [dt for dt in (rdb.DOSTYPE_PFS3, rdb.DOSTYPE_PDS3) if dt in needed]
    if not wanted:
        wanted = [rdb.DOSTYPE_PFS3]
    out = []
    for dostype in wanted:
        out.append(rdb.FileSystem(dostype=dostype, seglist=binary,
                                  version=version))
        shown = f" version {version >> 16}.{version & 0xFFFF}" if version else ""
        progress.log(f"Embedding {path.name} ({len(binary)} bytes) as "
                     f"{rdb.dostype_name(dostype)}{shown}")
    return out


def _add_missing_system(config: BuildConfig, volume, fixer,
                        progress: Progress) -> None:
    """Put what the Workbench disks have, and an imported drive has not, on it.

    A drive can boot and still bring no operating system: ClassicWB's carries
    no C:LoadWB, no C:IPrefs and no workbench.library, because those are
    Commodore's and cannot be given away, and its first boot asks for a
    Workbench disk to copy them from. Nothing already on the drive is
    replaced - what its author put there is what they meant.
    """
    disks = amigaos.scan(config.adf_folder, progress)
    chosen = amigaos.choose_set(disks, config.adf_version)
    if not chosen:
        progress.log(f"WARNING: no Workbench disks in {config.adf_folder}, so "
                     f"the drive keeps whatever it came with")
        return
    progress.step("Adding what the Workbench disks have and the drive has not")
    added = 0
    for match in sorted(chosen.values(), key=lambda m: m.role.order):
        with open(match.path, "rb") as handle:
            source = amigaos.Volume(handle)
            copied, _skipped = amigaos.copy_volume(
                source, volume, match.role.destination, progress,
                skip_existing=True, compat=fixer)
        added += copied
        progress.log(f"  {match.role.label}: {copied} file(s) the drive "
                     f"did not have")
    progress.log(f"{added} file(s) added from the Workbench disks")


def _install_amigaos(config: BuildConfig, handle, amiga: mbr.MbrPartition,
                     table: rdb.Rdb, progress: Progress) -> None:
    """Format the boot partition and copy Workbench onto it from ADFs."""
    partition = next((p for p in table.partitions if p.bootable),
                     table.partitions[0] if table.partitions else None)
    if partition is None:
        raise RuntimeError("there is no Amiga partition to install onto")

    progress.step("Looking for Workbench disks")
    disks = amigaos.scan(config.adf_folder, progress)
    progress.log(f"Found {len(disks)} recognisable install disks")
    versions = amigaos.available_versions(disks)
    if versions:
        progress.log("AmigaOS releases available: " + ", ".join(versions))
    chosen = amigaos.choose_set(disks, config.adf_version)
    if not chosen:
        raise RuntimeError(
            f"No Workbench install disks were found in {config.adf_folder}")
    for match in sorted(chosen.values(), key=lambda m: m.role.order):
        progress.log(f"  {match.role.label:10} {match.label}")
    missing = amigaos.missing_roles(chosen)
    if missing:
        raise RuntimeError("Missing the " + ", ".join(r.label for r in missing)
                           + " disk, which is required for an install.")

    needed = amigaos.estimate_size(chosen)
    available = partition.size_bytes(table.geometry)
    if available < needed:
        raise RuntimeError(
            f"{partition.drive_name} is {human_size(available)}, but the install "
            f"needs about {human_size(needed)}."
        )
    #  The limit is the ROM file system's, so it is not a fact about size: a
    #  PFS3 volume is meant to be bigger than this, and warning about it sends
    #  people off shrinking a partition that was right all along.
    if (available > amigafs.FFS_SAFE_LIMIT
            and amigafs.is_dos_family(partition.dostype)
            and amigafs.is_ffs(partition.dostype)):
        progress.log(
            f"WARNING: {partition.drive_name} is {human_size(available)} and "
            f"formatted FFS. AmigaOS 3.1's FFS is unreliable above "
            f"{human_size(amigafs.FFS_SAFE_LIMIT)}; a smaller system "
            f"partition, or PFS3, is safer."
        )

    offset = partition.byte_offset(table.geometry, amiga.start_bytes)
    dostype = partition.dostype
    if not amigafs.is_ffs(dostype) and dostype not in (rdb.DOSTYPE_PFS3,
                                                       rdb.DOSTYPE_PDS3):
        raise RuntimeError(
            f"{partition.drive_name} is {rdb.dostype_name(dostype)}; AmigaOS can "
            f"only be installed onto an FFS or PFS3 partition."
        )
    editor = _startup_sequence_editor(config, progress)
    #  One pass for the whole partition. Each overlay used to get its own, so
    #  no single one of them ever saw everything the card was given - and the
    #  floppies were seen by none of them.
    fixer = _make_fixer(config, progress)
    #  Resolved before the disks are copied, not after: the file system here
    #  creates files and never overwrites them, so whatever lands first wins.
    #  Asked for afterwards, a package's current release lost to whatever
    #  Workbench 3.1 shipped in 1994 - PeterK's icon.library among them.
    spec = next((s for s in config.amiga_partitions
                 if s.name.upper() == partition.drive_name.upper()), None)
    credit: dict[tuple[str, str], str] = {}
    landings = Landings()
    extra: list[tuple[str, str]] = []
    if spec is not None:
        software = _software(config, progress)
        credit.update(software.credit)
        extra = software.here(software.resolved)
        spec = dataclasses.replace(spec, overlays=software.here(spec.overlays))
    _refuse_other_processors(credit, fixer, progress)
    if extra and config.replace_older_software:
        fixer.displace(_displacing(extra, credit))
    fixer.supersede(config.leave_out or [])
    #  Any record an imported drive brings describes a card that no longer
    #  exists; this build writes its own in its place.
    fixer.displace([MANIFEST_PATH])
    #  ``credit`` is filled in above, and a line that has to name files from
    #  its own archive can only be judged with it: without it such a line reads
    #  as absent, the drive's own User-Startup is copied whole, and the lines
    #  this build meant to add have nowhere to go.
    if _package_startup_lines(config, credit=credit):
        fixer.keep_user_startup()
    volume = amigaos.install(handle, offset, partition.blocks(table.geometry),
                             chosen, progress,
                             volume_name=config.amiga_volume_name,
                             dostype=dostype, close=False,
                             edit=_BothPasses(editor, fixer))
    if editor is not None and not editor.inserted:
        progress.log("WARNING: S:Startup-Sequence could not be edited, so "
                     "LoadModule is never run: the modules on disk - the IDE "
                     "driver that reaches past 4 GB, and icon.library for "
                     "OS3.5 colour icons - will not replace the ROM's")
    #  Overlays (WHDLoad and the like) go on while the volume is still open;
    #  reopening a finished volume would mean rebuilding its allocation state.
    fixer.stop_displacing()
    if spec is not None:
        ordered = _layered_first(list(spec.overlays) + list(extra), credit)
        beaten = _settle_clashes(ordered, credit, fixer, progress)
        if spec.overlays or extra:
            spec = dataclasses.replace(
                spec, overlays=[pair for pair in ordered
                                if pair not in beaten])
            _apply_overlays(volume, spec, fixer, progress, landings)
        _give_drawers_icons(volume, spec, config, progress)
    _write_user_startup(volume, config, progress,
                        fixer.kept_user_startup, fixer.boot_scripts, credit)
    _write_manifest(volume, config,
                    list(spec.overlays) if spec is not None else [],
                    credit, progress, landings)
    #  Now that everything is on it, and not before: the graphics driver and
    #  the display-switching scripts depend on what the packages installed.
    fixer.finish(volume, progress)
    progress.step("Finalising the Amiga file system")
    volume.close()


class _BothPasses:
    """Show every file to the startup editor and to the compatibility pass.

    The floppies were only ever shown to the editor, so no compatibility rule
    saw the operating system itself - only the packages laid on top of it. A
    monitor driver sitting in the Storage disk was invisible, and a card built
    from floppies went out with no way to choose a screen mode.
    """

    #  The editor finishes with each tree, because it has to put its lines
    #  into the Startup-Sequence as the disk carrying it is copied. The
    #  compatibility pass is finished once, by the builder, when the volume
    #  is full.
    finish_with_each_tree = True

    def __init__(self, editor, fixer):
        self.editor = editor
        self.fixer = fixer

    def offer(self, relative: str, data: bytes) -> bytes:
        if self.editor is not None:
            data = self.editor.offer(relative, data)
        return self.fixer.offer(relative, data)

    def skip(self, relative: str) -> bool:
        if self.editor is not None and self.editor.skip(relative):
            return True
        return self.fixer.skip(relative)

    def finish(self, target, progress: Progress) -> None:
        if self.editor is not None:
            self.editor.finish(target, progress)


def _startup_sequence_editor(config: BuildConfig, progress: Progress):
    """What has to run before Workbench draws its first icon.

    LoadModule, putting the drive's newer copies of ROM modules in place of
    the ROM's: icon.library, which has to be soft-kicked before ``IPrefs``
    opens the ROM's, and the IDE driver that reaches past 4 GB.  Neither can
    wait for ``S:User-Startup``.
    """
    chosen = packages.expand(config.package_keys)
    if not any((p.boot_library or p.loads_modules) and p.key in chosen
               for p in packages.CATALOGUE):
        return None
    if config.os_cd:
        from . import amigacd                                 # noqa: PLC0415
        release = amigacd.RELEASES_BY_KEY.get(config.os_cd_release)
        if release is not None and release.loads_its_own_modules:
            #  Its ROM update brings the driver and icon.library, and on a
            #  3.1 ROM loading more over it crashed the machine.
            return None
    #  LoadModule, not LoadResident.  LoadResident cannot displace a library
    #  that is already in the system list, and icon.library is there from the
    #  moment the machine starts; LoadModule loads the replacement and soft
    #  resets so it is in place from the next boot onwards.  This is exactly
    #  what the ready-made distributions do, early in their own startup.
    #
    #  AUTO, and nothing named.  AUTO resets only when it has actually
    #  installed something, so the second pass finds the modules resident and
    #  carries on; without it a card whose modules did not survive the reset
    #  looped, two resets deep, with a black screen.  It finds icon.library in
    #  LIBS: and the IDE driver in Devs/<model> by itself.
    #
    #  Only below Kickstart 3.1.4 (exec V46), which is the only Kickstart
    #  either is for: from 3.1.4 the ROM's own icon.library draws colour icons
    #  and its scsi.device reaches past 4 GB, and AmigaOS 3.2 loads its own
    #  modules with its ROM update.  Run on a 3.2 ROM, LoadModule found 3.2's
    #  disk copies of exec.library "already resident" and failed - and so
    #  does naming LIBS:workbench.library there.  FailAt 21 around it as
    #  well: a failing command ends the Startup-Sequence at a Shell prompt,
    #  and a module that is already in place is no reason to stop a boot.
    #
    #  The IF EXISTS on C:LoadModule matters too: a Startup-Sequence that
    #  calls a command that is not there is worse than one that skips it.
    return amigaos.StartupSequenceEditor(
        [f"Version >NIL: exec.library {LARGE_DRIVE_KICKSTART}",
         "IF WARN",
         "   IF EXISTS C:LoadModule",
         "      FailAt 21",
         "      C:LoadModule AUTO",
         "      FailAt 10",
         "   EndIF",
         "EndIF"], progress)


def _package_startup_lines(config: "BuildConfig", boot: str = "",
                           progress: Progress | None = None,
                           credit: dict[tuple[str, str], str] | None = None
                           ) -> list[str]:
    """The lines the chosen software needs in S:User-Startup, in order."""
    return [line for _key, lines in
            _startup_blocks(config, boot, progress, credit)
            for line in lines]


def _startup_blocks(config: "BuildConfig", boot: str = "",
                    progress: Progress | None = None,
                    credit: dict[tuple[str, str], str] | None = None,
                    keys: list[str] | None = None
                    ) -> list[tuple[str, list[str]]]:
    """The lines the chosen software needs, grouped by the package that
    asked for them.  Lines FamiOS brings come last under an empty key.

    ``credit`` maps each (source, destination) pair the build resolved to the
    package that asked for it, which is how a line that has to name the files
    its own archive shipped gets them: they are read back off what was put on
    the card rather than written into the catalogue.
    """
    blocks: list[tuple[str, list[str]]] = []
    #  expand() so that a package pulled in as a dependency gets its lines
    #  too: MUI is never ticked by name, and without its assigns muimaster
    #  cannot be found however completely its files were copied.
    for key in (packages.expand(config.package_keys) if keys is None
                else keys):
        package = packages.CATALOGUE_BY_KEY.get(key)
        if package is not None and config.installers != firstboot.NOW:
            package = packages.for_own_installer(package)
        if package is None or not package.startup:
            continue
        commands = _commands_run(package.startup)
        if _already_started(commands, boot):
            if progress is not None:
                progress.log(f"  {package.label} is already started by the "
                             f"drive's own boot, so no line is added for it")
            continue
        theirs = [pair for pair, whose in (credit or {}).items() if whose == key]
        filled = packages.complete_startup(package, theirs,
                                           config.startup_settings())
        if filled is None:
            #  Only where the files really are missing. A line left with its
            #  placeholder unfilled is what put an about window on the desktop
            #  at every boot, so nothing is written rather than something that
            #  runs the program wrongly.
            if progress is not None:
                why = ("needs files from its own archive on its startup line "
                       "and none were installed"
                       if package.startup_files
                       else "has a startup line this card cannot fill in")
                progress.log(f"  {package.label} {why}, so it is not started")
            continue
        blocks.append((key, list(filled)))
    if _homes(config):
        moves = _software(config, progress or Progress()).moves
        blocks = [(key, [compat.repath(line, moves) for line in lines])
                  for key, lines in blocks]
    #  After the packages: FamiOS starts on top of what they set up. These
    #  are the Installer's own ;BEGIN/;END blocks, so Remove FamiOS finds them.
    if config.famios_startup:
        blocks.append(("", list(config.famios_startup)))
    return blocks


def _commands_run(lines: tuple[str, ...] | list[str]) -> list[str]:
    """The C: commands a package's startup lines actually run.

    Only those: a line that makes an assign or opens an IF is part of a block
    and says nothing about what is started. MUI's lines are all assigns, so
    it names no command and can never be mistaken for one already running.
    """
    out = []
    for line in lines:
        found = re.match(r"^\s*(?:Run\s+)?(?:>NIL:\s+)?C:([A-Za-z0-9_.-]+)",
                         line)
        if found:
            out.append(found.group(1).lower())
    return out


def _already_started(commands: list[str], boot: str) -> bool:
    """Whether the drive's own boot scripts already run all of these.

    ClassicWB starts FBlit, FText and BlazeWCP from its Startup-Sequence, so
    adding the packages' lines to User-Startup started each of them a second
    time - pointless, and it made the log read as though the software were
    not installed unless you looked twice.

    All of them, not any: a package that runs two commands is only redundant
    when the drive runs both. And it is judged per package rather than per
    line, because a line on its own can be half of an IF block.
    """
    if not commands or not boot:
        return False
    return all(re.search(rf"(?:C:|/){re.escape(name)}(?![A-Za-z0-9_])",
                         boot, re.IGNORECASE)
               for name in commands)


#  A fail level no command reaches: what the imager adds to a boot script runs
#  at this, so nothing it adds can stop the boot.
GUARDED_FAIL_LEVEL = 21
#  AmigaDOS's own, and what the stock Startup-Sequence sets before it runs
#  S:User-Startup.
DEFAULT_FAIL_LEVEL = 10


def _fail_level_for_user_startup(boot: str) -> int:
    """The FailAt in force where the boot script runs S:User-Startup.

    Read from the drive's own Startup-Sequence: the last FailAt before the
    line that executes User-Startup. PiMiga runs it at 21, the stock 3.x
    script at 10; with nothing to read, AmigaDOS's own 10.
    """
    level = DEFAULT_FAIL_LEVEL
    for line in boot.splitlines():
        words = line.split(";", 1)[0].lower().split()
        if len(words) >= 2 and words[0] == "failat" and words[1].isdigit():
            level = int(words[1])
        elif "execute" in words and any("user-startup" in w for w in words):
            return level
    return DEFAULT_FAIL_LEVEL


STARTUP_BEGIN = ";BEGIN pistorm:"
STARTUP_END = ";END pistorm:"


def _marked_lines(blocks: list[tuple[str, list[str]]]) -> list[str]:
    """Each package's lines between its own markers, so they can be found
    again.  FamiOS's lines carry the Installer's markers already."""
    out: list[str] = []
    for key, lines in blocks:
        if not lines:
            continue
        if key:
            out += [STARTUP_BEGIN + key, *lines, STARTUP_END + key]
        else:
            out += lines
    return out


def _write_user_startup(volume, config: "BuildConfig",
                        progress: Progress, kept: bytes = b"",
                        boot: str = "",
                        credit: dict[tuple[str, str], str] | None = None
                        ) -> None:
    """Add the lines the chosen packages need to S:User-Startup.

    Workbench 3.1 runs this from its own Startup-Sequence if it is there, so
    it is where a package that has to be started, or soft-kicked over a ROM
    module, gets its chance.  Copying the file into LIBS: alone would leave
    the ROM version in use and the whole package inert.
    """
    blocks = _startup_blocks(config, boot, progress, credit)
    lines = _marked_lines(blocks)
    if not lines:
        return
    folder = volume.makedirs("S")
    #  _entry_exists is the lookup both writers share.  find_entry is the PFS3
    #  writer's own, and reaching for it worked on a PFS3 system drive and
    #  crashed the build at the last step on an FFS one.
    if volume._entry_exists(folder, "User-Startup") is not None:
        progress.log("  S:User-Startup already exists; left alone")
        return
    #  A drive being imported brings its own, which was held back during the
    #  copy so it could be written here with the packages' lines after it.
    #  Left whole and appended to: it is the distribution's own setup and
    #  replacing it would break the system this card is built on.
    head = ""
    if kept:
        head = kept.decode("latin-1")
        if not head.endswith("\n"):
            head += "\n"
    #  None of it may stop the boot. A command that fails in a script ends
    #  it at the CLI's fail level - CardPatch on the 3.2 ROM returns 10, and
    #  the machine stopped at a Shell before LoadWB. So the block runs at
    #  FailAt 21 and puts back the level the drive's own Startup-Sequence
    #  was at when it ran this file: FailAt is the CLI's, and outlives the
    #  script that set it.
    level = _fail_level_for_user_startup(boot)
    if level < GUARDED_FAIL_LEVEL:
        lines = ([f"FailAt {GUARDED_FAIL_LEVEL}"] + list(lines)
                 + [f"FailAt {level}"])
    body = (head
            + "\n; Added by the PiStorm imager for the software you chose.\n"
            + "\n".join(lines) + "\n")
    volume.write_file(folder, "User-Startup", body.encode("latin-1"),
                      check_existing=False)
    progress.log(f"  S:User-Startup written ({len(lines)} lines)")


#  Where the record of this build lands on the card.  S: because that is the
#  drawer a system's own bookkeeping lives in, and it is reachable as
#  SYS:S/PiStorm-Installed from a shell on any drive.
MANIFEST_PATH = "S/PiStorm-Installed"

#  A package merged into a drawer the system already owns is listed file by
#  file.  Past this many, the drawer is named once with a count instead - a
#  removal list nobody can read is no better than none.
MANIFEST_FILE_LIMIT = 200

#  Drawers that belong to AmigaOS, to Workbench, or to the card itself, and
#  are therefore never named in the record as something to delete.  Getting
#  this wrong in the other direction is the only way this file can do harm:
#  "Delete SYS:C ALL" takes AmigaDOS with it.
#
#  The bare drawers are the dangerous ones, and every package that merges into
#  one does so under exactly its own name - WHDLoad's commands into "C",
#  MUI's classes into "Libs" - so a rule based on the source drawer's name
#  matching would name C, Libs and S as whole drawers.  It is the destination
#  that decides, not the name it arrived under.
SYSTEM_DRAWERS = {
    "", "c", "s", "l", "libs", "devs", "prefs", "fonts", "locale",
    "utilities", "tools", "system", "wbstartup", "storage", "classes",
    #  Rexxc holds the ARexx commands. It is empty on some distributions and
    #  filled by the floppy install, and offering to remove it cost a card its
    #  whole ARexx - rx, rxlib, waitforport and the rest - while
    #  System/Rexxmast was still started at boot.
    "expansion", "rexx", "rexxc", "trashcan", "monitors", "disk",
    #  Ones this build creates to hold other things, which several packages
    #  land in side by side.
    "programs", "internet", "audio", "games", "demos", "storage/install",
    #  Nested drawers AmigaOS owns.
    "locale/catalogs", "locale/help", "prefs/env-archive", "prefs/presets",
    "devs/networks", "devs/dosdrivers", "devs/monitors", "devs/keymaps",
    "devs/printers", "libs/mui", "system/mui/libs/mui",
}


def _manifest_entries(pairs: list[tuple[str, str]],
                      credit: dict[tuple[str, str], str],
                      landings: dict | None = None
                      ) -> list[tuple[str, list[str]]]:
    """What each package really put on the card, as paths that can be deleted.

    Built from what the copy actually wrote, never from what was asked for.
    The first version walked the source tree instead and claimed five of
    ClassicWB's own libraries as NewInstaller's, because the overlay offered
    them and the drive already had them - reading its own log would have said
    "skipped guigfx.library: already exists". A record that names a file this
    build did not write is worse than no record: it is an instruction to
    delete somebody else's.

    A drawer is named as one line only when this build made it, so that
    everything inside it came from the package. Otherwise - a system drawer,
    or one the drive already had - the files are named one by one.
    """
    grouped: dict[str, list[str]] = {}
    order: list[str] = []
    for pair in pairs:
        source_text, destination = pair
        source = Path(source_text)
        key = credit.get(pair, "")
        package = packages.CATALOGUE_BY_KEY.get(key)
        if package is not None:
            label = package.label
        else:
            #  An overlay the user added themselves, or one the setup made.
            label = key or "Added by this build"
        where = str(destination).strip("/")
        written, made_the_drawer = (landings or {}).get(pair, (None, False))
        if written is None:
            #  No record of the copy: describe the intent, and never as a
            #  whole drawer, because nothing here knows what else is in it.
            written = _intended_paths(source, where)
            made_the_drawer = False
        if not written:
            continue
        own_drawer = (bool(where) and made_the_drawer
                      and where.lower() not in SYSTEM_DRAWERS)
        if own_drawer:
            landed = [f"{where}  ; whole drawer, {len(written)} "
                      f"file{'' if len(written) == 1 else 's'}"]
        elif len(written) > MANIFEST_FILE_LIMIT:
            landed = [f"{where or ':'}  ; {len(written)} files added here, "
                      f"too many to list"]
        else:
            landed = list(written)
        if label not in grouped:
            grouped[label] = []
            order.append(label)
        grouped[label] += landed
    return [(label, grouped[label]) for label in order]


def _intended_paths(source: Path, where: str) -> list[str]:
    """Where an overlay would land, for a caller that did not watch it copy."""
    if source.is_file():
        return [f"{where}/{source.name}" if where else source.name]
    if not source.is_dir():
        return []
    out = []
    for child in sorted(source.rglob("*")):
        if not child.is_file():
            continue
        relative = child.relative_to(source).as_posix()
        out.append(f"{where}/{relative}" if where else relative)
    return out


def _package_records(config: "BuildConfig", pairs: list[tuple[str, str]],
                     credit: dict[tuple[str, str], str],
                     landings: "Landings | dict | None" = None,
                     volume=None, startup=None,
                     elsewhere: "list[str] | None" = None
                     ) -> list["installed_record.InstalledPackage"]:
    """What the machine-readable half of the record says, per catalogue
    package: every file written with its size and SHA-1, the drawers this
    build made, and the lines it put in S:User-Startup.

    Only catalogue packages are recorded.  An overlay somebody added by hand
    has no key to remove it by.
    """
    when = datetime.datetime.now().strftime("%d-%b-%Y %H:%M")
    digests = getattr(landings, "digests", {})
    elsewhere = elsewhere or []
    records: dict[str, installed_record.InstalledPackage] = {}

    def record(key: str):
        package = packages.CATALOGUE_BY_KEY.get(key)
        if package is None:
            return None
        if key not in records:
            records[key] = installed_record.InstalledPackage(
                key, package.label, when)
        return records[key]

    for pair in pairs:
        target = record(credit.get(pair, ""))
        written, made = (landings or {}).get(pair, (None, False))
        if target is None or not written:
            continue
        where = str(pair[1]).strip("/")
        if where and made and where.lower() not in SYSTEM_DRAWERS \
                and where not in target.dirs:
            target.dirs.append(where)
        for path in written:
            if path in digests:
                target.files[path] = digests[path]
    #  A file that was already there belongs to this package too when another
    #  package lists it, so taking either off leaves it for the other.
    for pair, found in getattr(landings, "present", {}).items():
        target = record(credit.get(pair, ""))
        if target is None:
            continue
        for path, digest in found.items():
            held = any(path.lower() == other.lower()
                       for key, other_record in records.items()
                       if other_record is not target
                       for other in other_record.files) or any(
                path.lower() == other.lower() for other in elsewhere)
            if held:
                target.files.setdefault(path, digest)
    #  A drawer icon this build gave a drawer of its own belongs with it.
    for target in records.values():
        for drawer in target.dirs:
            icon = drawer + ".info"
            data = _read_back(volume, icon)
            if data is not None:
                target.files.setdefault(icon, installed_record.digest(data))
    if startup is None:
        startup = _startup_blocks(config, credit=credit)
    for key, lines in startup:
        target = record(key)
        if target is not None:
            target.startup = list(lines)
    return list(records.values())


def _read_back(volume, path: str) -> bytes | None:
    """A file's bytes off the volume being written, or None."""
    try:
        entry = volume.find(path)
        if entry is None or entry.is_dir:
            return None
        return volume.read_file(entry)
    except Exception:                                       # noqa: BLE001
        return None


def _manifest_text(config: "BuildConfig", pairs: list[tuple[str, str]],
                   credit: dict[tuple[str, str], str],
                   landings: dict | None = None,
                   records: "list[installed_record.InstalledPackage] | None"
                   = None) -> str:
    """The card's own record of what this build added to it.

    AmigaOS has no uninstaller and Commodore's Installer never had a removal
    facility, so anything put on a drive is removed by hand or not at all.
    Nothing here goes through Installer - the files are copied into place
    directly - so no Installer log exists to work from either.  This file is
    that record: every path this build wrote, under the package that asked
    for it, in a form that can be read on the Amiga with ``Type`` and acted
    on with ``Delete``.
    """
    entries = _manifest_entries(pairs, credit, landings)
    #  Software kept on another drive is recorded here too, where somebody
    #  looking for what was installed will look, under that drive's name.
    if _homes(config):
        software = _software(config, Progress())
        for drive in sorted(set(software.away.values())):
            entries += [(f"{label} (on {drive}:)",
                         [f"{drive}:{line}" for line in landed])
                        for label, landed in _manifest_entries(
                            software.kept_on(drive), software.credit)]
    startup = _package_startup_lines(config, credit=credit)
    if not entries and not startup and not config.famios_build:
        return ""
    when = datetime.datetime.now().strftime("%d-%b-%Y %H:%M")
    out = [
        "; What the PiStorm imager put on this card.",
        f"; Written {when}.",
        ";",
        "; AmigaOS has no uninstaller, and none of this was installed through",
        "; Commodore's Installer, so there is no install log to undo. To take",
        "; a package off this card, delete the paths listed under it:",
        ";",
        ";     Delete SYS:<path>          for a file",
        ";     Delete SYS:<path> ALL      for a drawer",
        ";",
        "; Paths are relative to the drive this file is on, unless they",
        "; start with the name of another drive.",
    ]
    for label, landed in entries:
        out.append("")
        out.append(f"; {label}")
        out += landed
    if config.famios_build and config.famios_staged:
        out.append("")
        out.append(f"; {config.famios_build}: its installer is in")
        out.append(f"; {config.famios_staged}, not yet run.")
    elif config.famios_build:
        out.append("")
        out.append(f"; {config.famios_build}, installed the way its own")
        out.append("; Installer does. Remove FamiOS takes it off again.")
    if startup:
        out.append("")
        out.append("; These lines were added to the end of S:User-Startup,")
        out.append("; and should come out with the software that needs them.")
        out += [f";     {line}" for line in startup]
    if records:
        out.append("")
        out.append("; Below, for the PiStorm imager's own use when it adds or")
        out.append("; takes software off this card.  Leave it as it is.")
        out += installed_record.render(records)
    return "\n".join(out) + "\n"


def _amiga_bytes(text: str) -> bytes:
    """Encode text for the Amiga, whatever a file name turns out to contain.

    File names come off the host with ``surrogateescape``: a byte that is not
    valid UTF-8 arrives as a lone surrogate, and MUI's ``Locale/Catalogs``
    holds several - ``fran\\udce7ais`` among them.  A plain latin-1 encode
    raises on those, which ended an hour-long build at its very last step.
    Encoding them back through ``surrogateescape`` restores the original byte,
    which is the byte the Amiga had in the first place.

    Anything genuinely outside latin-1 - a name that really is UTF-8, from a
    host folder rather than an Amiga archive - has no Amiga representation at
    all, so it becomes a question mark rather than an exception.
    """
    try:
        return text.encode("latin-1", "surrogateescape")
    except UnicodeEncodeError:
        cleaned = "".join(
            character if (ord(character) < 256
                          or 0xDC80 <= ord(character) <= 0xDCFF) else "?"
            for character in text)
        return cleaned.encode("latin-1", "surrogateescape")


def _write_manifest(volume, config: "BuildConfig",
                    pairs: list[tuple[str, str]],
                    credit: dict[tuple[str, str], str],
                    progress: Progress, landings: dict | None = None) -> None:
    """Write that record onto the drive the machine boots from."""
    try:
        _write_manifest_now(volume, config, pairs, credit,
                            progress, landings)
    except Exception as error:                              # noqa: BLE001
        #  This file is a convenience, written at the very end of a build
        #  that takes an hour.  Nothing about it is worth losing that build
        #  for, and the first version of it did exactly that: a latin-1
        #  encode raised on a French catalogue's name and took the card with
        #  it, unclosed and unformatted.
        progress.log(f"  WARNING: the record of what was installed could not "
                     f"be written ({error}). The card is unaffected.")


def _write_manifest_now(volume, config: "BuildConfig",
                        pairs: list[tuple[str, str]],
                        credit: dict[tuple[str, str], str],
                        progress: Progress,
                        landings: dict | None = None) -> None:
    """Write it, and let anything that goes wrong reach the caller."""
    records = _package_records(config, pairs, credit, landings, volume)
    body = _manifest_text(config, pairs, credit, landings, records)
    if not body:
        return
    folder = volume.makedirs("S")
    name = MANIFEST_PATH.rpartition("/")[2]
    if volume._entry_exists(folder, name) is not None:
        #  An earlier build's manifest, carried in with an imported drive.
        #  It describes a card that no longer exists, so it is not left to
        #  be read as though it described this one.
        progress.log(f"  S:{name} already exists and describes an earlier "
                     f"build; this build's record could not replace it")
        return
    volume.write_file(folder, name, _amiga_bytes(body),
                      check_existing=False)
    lines = sum(1 for line in body.splitlines() if not line.startswith(";"))
    progress.log(f"  S:{name} written: {lines} path(s) this build added")


def _landing_paths(pairs: list[tuple[str, str]]) -> dict[str, str | None]:
    """Where a set of overlays will put single files on the drive.

    Only files: a whole drawer is merged into whatever is already there, and
    refusing one during the copy would take out the drive's own contents
    along with it. Each file is mapped to the package's copy of it, so the
    copy pass can keep the system's own where that is the newer release.
    """
    out: dict[str, str | None] = {}
    for source, destination in pairs:
        path = Path(source)
        if path.is_file():
            out[f"{destination}/{path.name}" if destination
                else path.name] = str(path)
        elif destination:
            #  A drawer going onto the card needs its name free. ClassicWB
            #  keeps Visage as a *file* in Utilities, and this build wants a
            #  drawer of that name there - which ended an hour-long build
            #  outright. Only a file can ever be refused by this: the copy
            #  asks about files and never about drawers, so a drawer of the
            #  same name is merged into as before.
            out.setdefault(destination, None)
    return out


def _displacing(pairs: list[tuple[str, str]],
                credit: dict[tuple[str, str], str]) -> dict[str, str | None]:
    """What the packages put on the drive, for the copy to make room for.

    Each path names the package's copy, so a drive's own newer release of
    the same file can be kept.  Not for a TCP/IP stack: its commands belong
    to its own bsdsocket.library, and a same-named command from another stack
    is not a newer copy of it.  PiMiga's Roadshow AddNetInterface was kept
    over lwIP's for being version 4 against 1, and talked to the wrong stack.
    """
    out: dict[str, str | None] = {}
    for pair in pairs:
        package = packages.CATALOGUE_BY_KEY.get(credit.get(pair, ""))
        stack = package is not None and \
            package.role == packages.ROLE_TCP_IP_STACK
        for landing, source in _landing_paths([pair]).items():
            out[landing] = None if stack else source
    return out


def _boot_drive_is_filled(config: "BuildConfig") -> bool:
    """Whether the drive the machine boots from is filled from elsewhere."""
    return any(spec.bootable and (spec.content_hdf or spec.content_folder)
               for spec in config.amiga_partitions)


def _refuse_other_processors(credit: dict[tuple[str, str], str],
                             fixer, progress: Progress) -> None:
    """Leave out the builds for processors this machine has not got.

    A package that ships one binary per processor is installed by ``rename``,
    and its archive drawer is usually copied whole as well - so the others land
    beside it. iGame arrived as ``iGame`` plus ``iGame.030``, ``iGame.040`` and
    ``iGame.060``: three copies in one drawer, two for hardware that is not
    there, one byte for byte identical to the ``iGame`` next to it, and not one
    of them with an icon to click.

    ``outrank`` rather than ``displace`` because this has to still be in force
    when the packages' own files go on, which is exactly when these arrive.
    """
    by_key: dict[str, list[tuple[str, str]]] = {}
    for pair, key in credit.items():
        by_key.setdefault(key, []).append(pair)
    refused: dict[str, str] = {}
    for key, pairs in by_key.items():
        package = packages.CATALOGUE_BY_KEY.get(key)
        if package is not None:
            refused.update(packages.cpu_leftovers(package, pairs))
            refused.update(packages.redundant_installers(package, pairs))
    if refused:
        fixer.outrank(refused)
        progress.log(f"  {len(refused)} build(s) for other processors will be "
                     f"left out, the one this machine runs having been "
                     f"installed under its own name")


@dataclasses.dataclass
class _Software:
    """The chosen software, resolved once for the build and split by drive.

    ``resolved`` is what the packages added to the boot drive's own overlays;
    ``away`` maps each pair kept on another drive to that drive's device
    name, and ``moves`` maps where each of those lands to the same device,
    so every SYS: path to it can be pointed there instead.
    """

    resolved: list[tuple[str, str]]
    credit: dict[tuple[str, str], str]
    away: dict[tuple[str, str], str]
    moves: dict[str, str]

    def here(self, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """The pairs that stay on the drive the machine boots from."""
        return [pair for pair in pairs if pair not in self.away]

    def kept_on(self, drive: str) -> list[tuple[str, str]]:
        """The pairs kept on ``drive``."""
        return [pair for pair, home in self.away.items()
                if home.upper() == drive.upper()]


_BUILD_SOFTWARE: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "build_software", default=None)


def software_homes(config: "BuildConfig") -> dict[str, str]:
    """Which drive keeps each kind of software, where one was chosen.

    The drive the machine boots from keeps everything no other drive was
    given, so choosing it changes nothing and is not counted.
    """
    return {kind: spec.name for spec in config.amiga_partitions
            if not spec.bootable for kind in spec.software}


def _lands_at(pair: tuple[str, str]) -> list[str]:
    """Each file or drawer a pair puts on the drive, relative to it.

    A drawer's contents, not the drawer it goes into: AWeb pours its
    archive into Programs beside iGame's drawer, and saying all of Programs
    had moved would send iGame's paths to the wrong drive.
    """
    source, destination = Path(pair[0]), pair[1].strip("/")
    names = sorted(child.name for child in source.iterdir()) \
        if source.is_dir() else [source.name]
    return [f"{destination}/{name}" if destination else name
            for name in names]


def _drawers_moved_whole(pairs: list[tuple[str, str]],
                         away: dict[tuple[str, str], str],
                         credit: dict[tuple[str, str], str]) -> dict[str, str]:
    """The drawers a moved package owns outright, so their own paths move.

    "Assign AmiSSL: SYS:AmiSSL" names the drawer, not anything copied into
    it.  A drawer moves whole only when everything this build puts in it
    belongs to one package and went to the same drive, and - for a drawer
    at the top of the drive - when no other package in the catalogue ever
    uses it: Programs holding only AWeb on this card is still where iGame
    and anything the drive already had live.
    """
    landed = {pair: _lands_at(pair) for pair in pairs}
    candidates: dict[str, tuple[str, str]] = {}
    for pair, home in away.items():
        drawer = pair[1].strip("/")
        while drawer:
            candidates.setdefault(drawer, (home, credit.get(pair, "")))
            drawer = drawer.rpartition("/")[0]
    whole: dict[str, str] = {}
    for drawer, (home, key) in candidates.items():
        if packages.in_amigaos(drawer):
            continue
        if "/" not in drawer and not packages.owns_drawer(key, drawer):
            continue
        inside = [pair for pair, paths in landed.items()
                  if any(path.lower() == drawer.lower()
                         or path.lower().startswith(drawer.lower() + "/")
                         for path in paths)]
        #  Everything this build puts in it went to the same drive: one
        #  package's, or several that share it - AGS2 and its pictures both
        #  fill Programs/AGS2, and its script assigns AGS: to the drawer.
        if inside and all(away.get(pair) == home for pair in inside) \
                and ("/" in drawer
                     or all(credit.get(pair) == key for pair in inside)):
            whole[drawer] = home
    return whole


def _homes(config: "BuildConfig") -> dict[str, str]:
    """``software_homes`` for the whole card, even while one drive is rebuilt.

    Rebuilding a drive narrows the configuration to that drive, and the
    others' choices still decide where the software lives.
    """
    held = _BUILD_SOFTWARE.get()
    if held is not None and "homes" in held:
        return held["homes"]
    return software_homes(config)


def _keeps_software(spec: AmigaPartitionSpec) -> bool:
    return bool(spec.software) and not spec.bootable


def _fills(spec: AmigaPartitionSpec) -> bool:
    """Whether the build puts anything on this drive beyond formatting it."""
    return bool(spec.content_folder or spec.content_hdf
                or _keeps_software(spec))


def _homes_by_package(pairs: list[tuple[str, str]],
                      credit: dict[tuple[str, str], str],
                      homes: dict[str, str]) -> dict[str, str | None]:
    """The drive each chosen package is kept on.

    Its category's drive - except that a package and what it needs, filling
    the same drawer of their own, stay together on the package's drive. AGS2
    is Games and its pictures are System, and both fill Programs/AGS2: kept
    apart, the menu program went to the Games drive and its icon stayed on
    System, so double clicking it started nothing.
    """
    where: dict[str, set[str]] = {}
    for pair in pairs:
        key = credit.get(pair, "")
        drawer = pair[1].strip("/").lower()
        if key and drawer and not packages.in_amigaos(drawer) \
                and drawer not in packages.WORKBENCH_DRAWERS:
            where.setdefault(key, set()).add(drawer)
    home_of: dict[str, str | None] = {}
    for key in where.keys() | {credit[pair] for pair in pairs
                               if pair in credit}:
        package = packages.CATALOGUE_BY_KEY.get(key)
        home_of[key] = homes.get(package.category.value) if package else None
    for key in list(home_of):
        for need in packages.expand([key]):
            if need != key and need in home_of \
                    and where.get(key, set()) & where.get(need, set()):
                home_of[need] = home_of[key]
    return home_of


def _software(config: "BuildConfig", progress: Progress) -> _Software:
    """The chosen software, resolved and placed - once per build.

    Every drive asks, in whatever order they are written, and resolving it
    a second time would fetch and unpack every archive again.
    """
    held = _BUILD_SOFTWARE.get()
    if held is not None and "software" in held:
        return held["software"]
    boot = next((spec for spec in config.amiga_partitions if spec.bootable),
                None)
    existing = list(boot.overlays) if boot is not None else []
    credit: dict[tuple[str, str], str] = {}
    resolved = _package_overlays(config, existing, progress, credit)
    homes = _homes(config)
    home_of = _homes_by_package(existing + resolved, credit, homes)
    away: dict[tuple[str, str], str] = {}
    for pair in existing + resolved:
        home = home_of.get(credit.get(pair, ""))
        if home and not packages.in_amigaos(pair[1]):
            away[pair] = home
    moves = {landing: home for pair, home in away.items()
             for landing in _lands_at(pair)}
    moves.update(_drawers_moved_whole(existing + resolved, away, credit))
    for home in sorted(set(away.values())):
        progress.log(f"  Kept on {home}: "
                     + ", ".join(sorted({packages.CATALOGUE_BY_KEY[
                         credit[pair]].label for pair, drive in away.items()
                         if drive == home})))
    resolved = resolved + _first_boot_runner(config, credit, away, progress)
    software = _Software(resolved, credit, away, moves)
    if held is not None:
        held["software"] = software
    return software


def _first_boot_runner(config: "BuildConfig",
                       credit: dict[tuple[str, str], str],
                       away: dict[tuple[str, str], str],
                       progress: Progress) -> list[tuple[str, str]]:
    """The WBStartup project that runs the staged installers, if wanted.

    Only installers on the boot drive are run: one kept on another drive
    is left for its owner. FamiOS goes last, on top of what the rest set up.
    """
    if not firstboot.runs_installers(config.installers):
        return []
    found = packages.staged_installers(
        {pair: key for pair, key in credit.items() if pair not in away})
    by_hand = {p.key for p in packages.CATALOGUE if p.run_by_hand}
    jobs = [firstboot.Job(packages.CATALOGUE_BY_KEY[i.package].label
                          if i.package in packages.CATALOGUE_BY_KEY
                          else i.package, i.drawer, i.script, i.options)
            for i in found if i.package not in by_hand]
    if config.famios_staged and config.installers == firstboot.FIRST_BOOT:
        jobs.append(firstboot.Job("FamiOS", config.famios_staged, "Install"))
    if not jobs:
        return []
    jobs = firstboot.ordered(jobs, last=(config.famios_staged,))
    if packages.INSTALLER_KEY not in packages.expand(
            config.package_keys or [], config.os_release()) \
            and not packages.CATALOGUE_BY_KEY[packages.INSTALLER_KEY] \
            .provided_by(config.os_release()):
        progress.log("  Commodore's Installer is neither selected nor part of "
                     "this AmigaOS, so the installers are left in "
                     "Storage/Install to run by hand")
        return []
    pairs = firstboot.write(packages.cache_dir() / "firstboot", jobs)
    progress.log("  First boot: " + ", ".join(job.label for job in jobs)
                 + " will be installed by their own installers")
    return pairs


def _package_overlays(config: "BuildConfig", existing: list[tuple[str, str]],
                      progress: Progress,
                      credit: dict[tuple[str, str], str] | None = None
                      ) -> list[tuple[str, str]]:
    """Resolve the chosen software into files to copy onto the drive.

    Each package is fetched from its publisher - Aminet, or the project that
    makes it - and cached between builds.

    ``credit``, if given, is filled in with which package each pair came from,
    so the card can be told afterwards what was put on it and by whom.
    """
    if not config.package_keys:
        return []
    chipset, display = config.package_screen()
    progress.step("Adding the software you chose")
    by_package = packages.overlays_by_package(
        config.package_keys, chipset=chipset, display=display,
        progress=progress, pi=config.pi(), cpu=config.cpu(),
        emu68_tag=config.release_tag, kernel=config.driver_flavour(),
        machine=config.machine(), insisted=config.against_advice or (),
        release=config.os_release(), emu68=config.runs_emu68(),
        own_installers=config.installers != firstboot.NOW,
        network=config.network_settings(),
        choices=config.package_choices)
    resolved = [pair for _key, pairs in by_package for pair in pairs]

    def credited(pairs: list[tuple[str, str]],
                 key: str) -> list[tuple[str, str]]:
        """``pairs``, noted in ``credit`` as ``key``'s."""
        if credit is not None:
            for pair in pairs:
                credit.setdefault(pair, key)
        return pairs

    for key, pairs in by_package:
        credited(pairs, key)
    #  The quick setup resolves the same packages while it assembles the
    #  configuration, so those pairs may already be on the partition. Adding
    #  them twice would copy every file twice; leaving them out of this list
    #  would drop them entirely for a build driven from the pages, where
    #  nothing resolved them earlier.
    already = {(source, destination) for source, destination in existing}
    out = [pair for pair in resolved if pair not in already]
    #  A second launcher is the same package's files again under another
    #  destination, so it is built from what iGame itself resolved to.
    for launcher in packages.CATALOGUE:
        if not launcher.per_content_drive:
            continue
        its_pairs = [pair for key, pairs in by_package if key == launcher.key
                     for pair in pairs]
        out += credited(_igame_instances(config, progress, its_pairs,
                                         launcher), launcher.key)
    for key, _pairs in by_package:
        package = packages.CATALOGUE_BY_KEY.get(key)
        if package is not None and package.content_menu:
            out += credited(_content_menu(config, package, resolved, progress),
                            key)
        if package is not None and package.kickstart_drawer:
            out += credited(_kickstart_images(config, package, progress,
                                              resolved), key)
    return out


def _content_menu(config: "BuildConfig", package: "packages.Package",
                  resolved: list[tuple[str, str]],
                  progress: Progress) -> list[tuple[str, str]]:
    """A launcher's menu, written from the games on the drives being filled.

    The drives are the content partitions the build fills from a folder on
    this computer; what is left off them is left out of the menu as well.
    WHDLoad's own binary - one of the files being installed - says which
    icon settings are WHDLoad options.
    """
    from . import gamemenu                                  # noqa: PLC0415
    boot = {spec.name.upper() for spec in config.amiga_partitions
            if spec.bootable}
    drives = [gamemenu.Drive((spec.volume_name or spec.name).strip(),
                             Path(spec.content_folder),
                             tuple(spec.exclude or ()), WHDLOAD_DRAWER)
              for spec in config.amiga_partitions
              if spec.content_folder and spec.name.upper() not in boot
              and Path(spec.content_folder).is_dir()]
    if not drives:
        progress.log(f"  {package.label}: no drive is being filled with "
                     f"games, so its menu is empty")
        return []
    whdload = next((Path(source) for source, destination in resolved
                    if Path(source).name.lower() == "whdload"
                    and destination.lower() == "c"), None)
    words = gamemenu.option_words(whdload) if whdload is not None else set()
    layout = (gamemenu.AGA if config.machine().aga else gamemenu.NATIVE)
    into = _scratch("pistorm-menu-")
    count = gamemenu.build(drives, into, layout, words,
                           package.key in (config.with_media or []), progress)
    progress.log(f"  {package.label}: a menu of {count} game(s), in the "
                 f"{layout.name} layout")
    return [(str(into), package.content_menu)]


def whdload_rom_source(config: "BuildConfig") -> tuple[str, str | None]:
    """Where WHDLoad's Kickstarts are taken from, and the rom.key for them.

    The folder chosen for them, or else the one the card's own Kickstart
    came from - where people keep the rest of theirs. A rom.key in that
    folder is the one for its ROMs; the card's own is only used where the
    folder has none.
    """
    folder = config.whdload_kickstarts or (
        str(Path(config.kickstart_path).parent) if config.kickstart_path
        else "")
    if not folder:
        return "", None
    key = None if (Path(folder) / "rom.key").exists() \
        else (config.kickstart_key or None)
    return folder, key


def _kickstart_images(config: "BuildConfig", package: "packages.Package",
                      progress: Progress,
                      resolved: list[tuple[str, str]]
                      ) -> list[tuple[str, str]]:
    """The user's own ROMs a package can use, decrypted, under its names.

    Which ROMs, and the names, are read from the relocation tables the
    build is putting in the same drawer: WHDLoad uses an image only beside
    its table. Nothing but the one folder is searched: these are somebody's
    own ROMs, and the place they said they keep them is the place to look.
    """
    folder, key = whdload_rom_source(config)
    if not folder:
        progress.log(f"  {package.label}: no folder of Kickstarts was chosen, "
                     f"so {package.kickstart_drawer} has no images")
        return []
    tables = packages.kickstart_tables(package, resolved)
    if not tables:
        progress.log(f"  {package.label}: no relocation tables are being "
                     f"installed, so no Kickstart image would be used")
        return []
    found = kickstart.whdload_images(folder, tables, key)
    if not found:
        progress.log(f"  {package.label}: none of the ROMs in {folder} is one "
                     f"it can use, so {package.kickstart_drawer} is left "
                     f"without Kickstart images")
        return []
    #  A folder of this build's own: the images are the user's ROMs, made
    #  afresh each time, and a fixed folder in the cache was left owned by
    #  root after a card was written with administrator rights - so the next
    #  build could neither clear it nor write into it, and stopped.
    staged = _scratch("pistorm-kickstarts-")
    out = []
    for name, data, info in found:
        (staged / name).write_bytes(data)
        out.append((str(staged / name), package.kickstart_drawer))
        progress.log(f"  {package.label}: {package.kickstart_drawer}/{name} "
                     f"from {info.path.name}")
    return out


#  The drawer a game collection keeps its WHDLoad installs in, by convention.
WHDLOAD_DRAWER = "whdload"


def _content_drives(config: "BuildConfig") -> list[tuple[str, str]]:
    """The drives this build fills with content, as (volume, WHDLoad drawer).

    Only drives this build actually put something on, and the WHDLoad drawer
    inside is named only where it is really there: pointing a launcher at a
    drawer that does not exist is how a donor's own list behaved, and it is
    no better written by us.
    """
    boot = {spec.name.upper() for spec in config.amiga_partitions
            if spec.bootable}
    out: list[tuple[str, str]] = []
    for spec in config.amiga_partitions:
        if spec.name.upper() in boot or not spec.content_folder:
            continue
        volume = (spec.volume_name or spec.name).strip()
        if not volume:
            continue
        inside = ""
        try:
            #  A drawer on the content folder itself, not the package of the
            #  same name: every game collection ever assembled puts its
            #  installs in one called WHDLoad, and that is what a launcher
            #  has to be pointed at.
            inside = next((child.name for child in Path(spec.content_folder)
                           .iterdir()
                           if child.is_dir()
                           and child.name.lower() == WHDLOAD_DRAWER), "")
        except OSError:
            inside = ""
        out.append((volume, inside))
    return out


def _igame_instances(config: "BuildConfig", progress: Progress,
                     launcher_pairs: list[tuple[str, str]],
                     launcher: "packages.Package"
                     ) -> list[tuple[str, str]]:
    """One launcher per content drive, each scanning only its own.

    iGame keeps the drawers it scans in ``collections.prefs``, one section
    for each list it holds, and its Aminet archive ships none: installed
    cleanly it comes up with nothing to scan and no way to know where
    anything went. The build knows which drives it filled, so it says so.

    One list covering every drive put games and demos in the same window,
    which is not what either is for - a demo is not a game, and scrolling
    past four hundred of one to reach the other is nobody's idea of a
    launcher. So each content drive gets its own installation, the way
    PiMiga does it: the first keeps the familiar name, and any drive after
    it gets a launcher named for the drive, so a card with a Demos drive
    arrives with iDemos beside iGame.

    Nothing is named in this source.  The drives and their names come from
    the partitions the user set up; where the launcher lives, what it is
    called and the name of the file listing what it scans all come from the
    catalogue entry passed in - so a different launcher added later needs no
    change here.
    """
    if launcher.key not in packages.expand(config.package_keys or []):
        return []
    if not launcher.download or not launcher.content_list:
        return []
    #  Where the package installs itself: the shortest of its destinations,
    #  which every other one is inside.
    homes = {dest for _inside, dest in launcher.download.items}
    if not homes:
        return []
    home = min(homes, key=len)
    parent, _, drawer = home.rpartition("/")
    #  A copy for a second drive is named for that drive, keeping whatever
    #  the program's own name starts with - iGame gives iDemos.
    prefix = re.match("[a-z]*", drawer).group()

    drives = _content_drives(config)
    if not drives:
        return []
    out: list[tuple[str, str]] = []
    for index, (volume, inside) in enumerate(drives):
        named = f"{prefix}{volume.strip(':')}"
        where = home if index == 0 else f"{parent}/{named}" if parent else named
        if index:
            #  A second installation is the same program again, so the
            #  files it was given are copied a second time. Only the
            #  destination differs.
            out += [(source, dest.replace(home, where, 1))
                    for source, dest in launcher_pairs]
        line = f"{volume}:{inside}" if inside else f"{volume}:"
        written = (_scratch("pistorm-launcher-")
                   / launcher.content_list)
        head = f"[{launcher.content_section}]\n" \
            if launcher.content_section else ""
        tail = "\n" if launcher.content_section else ""
        written.write_text(head + line + "\n" + tail)
        out.append((str(written), where))
        progress.log(f"  {where.rpartition('/')[2]} will scan {line}")
    return out


def _drawer_exists(volume, destination: str) -> bool:
    """Whether the drive already has this drawer, before an overlay makes it.

    It decides whether a drawer may be named in the record as one thing to
    delete. A drawer this build created holds nothing but what this build put
    in it; a drawer that was already there - ClassicWB's own ``System/MUI``,
    which our MUI merges 56 files into and skips 339 - does not, and naming it
    would offer up the drive's own files under a package's name.
    """
    if not destination:
        return True
    block = volume.root
    for name in destination.strip("/").split("/"):
        found = volume._entry_exists(block, name)
        if found is None:
            return False
        #  FFS hands back an Entry and PFS3 a (anode, is_dir) pair; both take
        #  their own number back as a parent.
        if isinstance(found, tuple):
            block, is_dir = found[0], bool(found[1])
        else:
            block, is_dir = found.block, found.is_dir
        if not is_dir:
            return False
    return True


def _layered_first(overlays: list[tuple[str, str]],
                   credit: dict | None) -> list[tuple[str, str]]:
    """``overlays`` with a package laid over another ahead of the one it sits on.

    AmiSSL 6 carries the certificates and the same files as AmiSSL 5 in the
    same drawer. A file that already exists is left as it is, so the first
    package to write a merged tree wins; the one added on top goes first so
    that its copies are the ones kept. Files with a version are settled
    by ``_settle_clashes`` whatever the order.
    """
    def layered(key: str) -> bool:
        package = packages.CATALOGUE_BY_KEY.get(key)
        return package is not None and any(
            packages.top_drawers(package) & packages.top_drawers(base)
            for need in package.requires
            if (base := packages.CATALOGUE_BY_KEY.get(need)) is not None)

    return sorted(overlays,
                  key=lambda pair: not layered((credit or {}).get(pair, "")))


def _settle_clashes(overlays: list[tuple[str, str]], credit: dict | None,
                    fixer, progress: Progress) -> set[tuple[str, str]]:
    """When two packages carry the same file, keep the newer one.

    Which copy landed used to be settled by nothing better than the order of
    the catalogue. The first package to write a path won and the second was
    skipped with one line - "already present, left as it is" - in an hour-long
    log, on the reasoning that whatever got there first was "no worse than
    this copy". It is not always. NewInstaller bundles ``identify.library``
    and is listed before the identify package, so every card came out with
    NewInstaller's copy and the library the user had actually ticked was left
    out without anything saying the choice had not been honoured.

    Versions are read out of the files themselves, from the ``$VER:`` string
    the Amiga uses for exactly this, so no package has to be told about any
    other. Where neither carries one, the file a package names for itself
    beats one that merely happens to be inside another package's archive.
    """
    #  landed path -> list of (package, is a file it names for itself, source)
    seen: dict[str, list[tuple[str, bool, Path, tuple[str, str]]]] = {}
    for pair in overlays:
        source_text, destination = pair
        source = Path(source_text)
        who = (credit or {}).get(pair, "")
        if source.is_dir():
            for child in source.rglob("*"):
                if child.is_file():
                    landed = amigaos.landed_path(
                        destination, str(child.relative_to(source)))
                    seen.setdefault(landed.lower(), []).append(
                        (who, False, child, pair))
        elif source.is_file():
            landed = amigaos.landed_path(destination, source.name)
            seen.setdefault(landed.lower(), []).append(
                (who, True, source, pair))

    refused: dict[str, str] = {}
    dropped: set[tuple[str, str]] = set()
    for landed, claims in seen.items():
        if len({who for who, _named, _src, _pair in claims}) < 2:
            continue                    # one package, or nothing to weigh
        ranked = []
        for who, named, src, pair in claims:
            try:
                version = content.version_of(src.read_bytes())
            except OSError:
                version = None
            #  Ranked by version, then by whether the package names the file
            #  for itself: a copy that merely happens to sit inside somebody
            #  else's archive is the weaker claim when neither says a version.
            ranked.append((version or (-1, -1), named, who, src, pair))
        ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
        best = ranked[0]
        if not best[1]:
            #  The winner is itself buried in a tree, so there is no way to
            #  refuse the loser by path without refusing the winner too.
            #  Leave it alone and say so rather than lose the file.
            progress.log(f"  NOTE: {landed} is carried by more than one "
                         f"package and none installs it under its own name; "
                         f"whichever is written first is kept.")
            continue
        better = (f"{best[0][0]}.{best[0][1]}" if best[0][0] >= 0
                  else "the copy it names for itself")
        for version, named, who, _src, pair in ranked[1:]:
            shown = (f"{version[0]}.{version[1]}" if version[0] >= 0
                     else "no version")
            if named:
                #  A file the losing package names for itself is protected
                #  from refusal by path, so it has to go from the list.
                dropped.add(pair)
            else:
                refused[landed] = (
                    f"{who or 'another package'} carries {shown}; "
                    f"{best[2] or 'the package you chose'} installs {better}")
            progress.log(
                f"  {landed}: {best[2] or 'the chosen package'} wins - "
                f"{better} beats {who or 'another package'}'s {shown}")
    if refused:
        fixer.outrank(refused)
    return dropped


class Landings(dict):
    """What each overlay put on the drive, and the digest of every file."""

    def __init__(self):
        super().__init__()
        self.digests: dict[str, tuple[int, str]] = {}
        #  Files an overlay found already on the drive, per overlay.
        self.present: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}


def _apply_overlays(volume, spec: AmigaPartitionSpec, fixer,
                    progress: Progress,
                    landings: dict | None = None) -> None:
    """Copy extra files or folders on top of a filled partition.

    ``landings``, if given, is filled in with what each overlay really put on
    the drive: the paths written, and whether this build made the drawer they
    went into.
    """
    for source_text, destination in spec.overlays:
        pair = (source_text, destination)
        source = Path(source_text)
        if not source.exists():
            progress.log(f"  overlay missing, skipped: {source}")
            continue
        if source.is_dir():
            made_the_drawer = not _drawer_exists(volume, destination)
            written: list[str] = []
            found: dict[str, tuple[int, str]] = {}
            try:
                copied, _renamed = amigaos.install_tree(
                    volume, source, destination, progress, compat=fixer,
                    merge=True, written=written,
                    digests=getattr(landings, "digests", None),
                    present=found if hasattr(landings, "present") else None)
            except (amigafs.AmigaFsError, pfs3.Pfs3Error) as error:
                #  One package colliding with the drive is not a reason to
                #  throw away a card that took an hour to build. Say which,
                #  and go on with the rest.
                progress.log(f"  WARNING: {source.name} could not be "
                             f"installed into {destination or ':'} - {error}. "
                             f"Everything else is unaffected.")
                continue
            if found:
                landings.present.setdefault(pair, {}).update(found)
            if landings is not None and written:
                already, made = landings.get(pair, ([], made_the_drawer))
                landings[pair] = (already + written, made and made_the_drawer)
            progress.log(f"  overlay: {source.name}/ -> {destination or ':'} "
                         f"({copied} files)")
        else:
            parent = volume.makedirs(destination) if destination else volume.root
            #  A tree copied as an overlay goes through the compatibility pass;
            #  a single file did not, so a package that is one file - WHDLoad's
            #  own preferences among them - was written exactly as found.
            if volume._entry_exists(parent, source.name) is not None:
                #  Whatever is there came from the floppies or an earlier
                #  package and is no worse than this copy.  A tree copy has
                #  always skipped in this situation; a single file raised, and
                #  ended the whole build over one duplicate file.
                progress.log(f"  overlay: {source.name} already present in "
                             f"{destination or ':'}, left as it is")
                continue
            data = source.read_bytes()
            if fixer is not None:
                relative = amigaos.landed_path(destination, source.name)
                data = fixer.offer(relative, data)
                #  A tree's files have always been able to be refused - an
                #  emulator's monitor is kept back and written out again under
                #  the name this machine's board uses. A single file could not
                #  be, so it went on the card unchanged and under the old name.
                #  A file this package names for itself: it cannot be
                #  outranked, because it is what won.
                if fixer.skip(relative, named=True):
                    continue
            volume.write_file(parent, source.name, data, check_existing=True)
            if landings is not None:
                landed = amigaos.landed_path(destination, source.name)
                landings[pair] = ([landed], False)
                if hasattr(landings, "digests"):
                    landings.digests[landed] = installed_record.digest(data)
            progress.log(f"  overlay: {source.name} -> {destination or ':'}")


def _drawer_icons_from_the_drive(spec: AmigaPartitionSpec,
                                 progress: Progress) -> Path | None:
    """The imported drive's own drawer icons, to copy the desktop's style."""
    if not spec.content_hdf:
        return None
    borrowed = _scratch("pistorm-drive-icon-")
    try:
        reader, _label = amigaos.open_amiga_volume(spec.content_hdf,
                                                   spec.content_hdf_partition)
    except Exception as error:                              # noqa: BLE001
        progress.log(f"  could not read the drive's own drawer icons "
                     f"({error}); the Workbench disks will be used instead")
        return None
    try:
        found = amigaos.drawer_icons_from_volume(reader, borrowed)
    finally:
        try:
            reader.f.close()
        except Exception:                                   # noqa: BLE001
            pass
    if not found:
        return None
    progress.log(f"  {found} drawer icon(s) taken from the drive, so new "
                 f"drawers match the desktop it came with")
    return borrowed


def _give_drawers_icons(volume, spec: AmigaPartitionSpec,
                        config: "BuildConfig", progress: Progress) -> None:
    """Make the drawers this build created visible on Workbench.

    Copying a package into ``Programs`` or ``Internet`` creates the drawer but
    not its icon, and a drawer with no icon does not appear on Workbench at
    all.  Every browser and launcher the user ticked went onto the card and
    then could not be found from the desktop.

    The drawers to cover are taken from where the packages were actually put,
    rather than a fixed list, so a package added later is covered by having a
    destination at all.  ``Storage`` is added because the real Commodore
    installer creates that drawer *and* its icon, while installing from the
    ADFs here creates only the drawer.
    """
    wanted: list[str] = ["Storage"]
    for _source, destination in spec.overlays:
        path = str(destination).strip("/")
        while path:
            if path not in wanted:
                wanted.append(path)
            path = path.rpartition("/")[0]

    #  Where to find real drawer icons. The drive being imported comes first:
    #  its own drawers are the style the desktop is already in, and a drawer
    #  this build adds beside them should not be the one that looks foreign.
    #  The Workbench disks are the fallback, and the only source when a card
    #  is built from floppies alone.
    sources: list[Path] = []
    borrowed_from_drive = _drawer_icons_from_the_drive(spec, progress)
    if borrowed_from_drive is not None:
        sources.append(borrowed_from_drive)
    if config.adf_folder:
        borrowed = _scratch("pistorm-drawer-icon-")
        if amigaos.drawer_icon_from_disks(config.adf_folder, borrowed):
            sources.append(borrowed)

    written = amigaos.ensure_drawer_icons(volume, wanted, sources, progress)
    if written:
        progress.log(f"{written} drawer(s) given an icon")


def _make_fixer(config: BuildConfig, progress: Progress) -> "compat.Compatibility":
    """The compatibility pass, set up the same way wherever it is used."""
    fixer = compat.Compatibility(progress, enabled=config.fix_compatibility,
                                 rtg=config.rtg_display,
                                 native=config.native_display,
                                 workbench_on_rtg=config.workbench_on_rtg,
                                 off_desktop=config.off_desktop or (),
                                 #  So a distribution's own boot script gets
                                 #  the same soft-kick line a Workbench
                                 #  install does.
                                 startup_editor=_startup_sequence_editor(
                                     config, progress))
    #  The RTG driver has to match the Emu68 the card boots: 1.1 crashes on
    #  the driver 1.0 uses, and the other way round.
    fixer.emu68_tag = config.release_tag or ""
    #  The RTG subsystem, whichever package provides it: the one package that
    #  an RTG screen cannot do without.  Named by what it is rather than by
    #  its key, so the check follows the catalogue.
    if any(p.rtg_only and p.essential and p.key in (config.package_keys or ())
           for p in packages.CATALOGUE):
        fixer.expect_picasso()
    #  Only once its file is known to be going onto the card: when the
    #  download fails the release's own driver is written instead.
    chosen = config.installed_package_keys()
    if any(p.supplies_rtg_card and p.key in chosen
           for p in packages.CATALOGUE):
        placed = _software(config, progress).resolved
        if any(Path(source).name == compat.EMU68_CARD
               for source, _destination in placed):
            fixer.expect_card()
    #  What each volume will be filled from, so a games list can be checked
    #  against what is actually going onto the card.
    for spec in config.amiga_partitions:
        if spec.content_folder:
            name = (spec.volume_name or spec.name).strip().upper()
            fixer.content[name] = (Path(spec.content_folder),
                                   tuple(spec.exclude or ()))
    if _homes(config):
        fixer.relocate(_software(config, progress).moves)
    if config.spare_files_folder:
        found = fixer.add_spares(config.spare_files_folder)
        if found:
            progress.log(f"{found} replacement file(s) available from "
                         f"{config.spare_files_folder}")
    return fixer


#  The icon a volume wears on the Workbench desktop.
VOLUME_ICON = "Disk.info"


def _card_icon(config: BuildConfig, progress: Progress) -> bytes | None:
    """The volume icon every drive on this card should wear.

    Taken from the drive the machine boots from, so a card looks like one card
    rather than a collection of drives from wherever each came. It is read from
    the *source* rather than from the finished volume, because the drives are
    filled in whatever order the partitions were listed and the boot drive is
    not reliably first.

    Two faults this answers. A drive filled from somebody else's tree brings
    that tree's volume icon - PiMiga's Games and Demos arrive wearing an 8 KB
    icon drawn for a different desktop - and a drive filled with nothing brings
    no icon at all, which is worse: with no ``Disk.info`` a volume never appears
    on Workbench, so the Work drive this build creates, formats and names could
    not be seen.
    """
    spec = next((s for s in config.amiga_partitions if s.bootable), None)
    if spec is None:
        return None
    data: bytes | None = None
    try:
        if spec.content_hdf:
            reader, _label = amigaos.open_amiga_volume(
                spec.content_hdf, spec.content_hdf_partition)
            try:
                entry = reader.find(VOLUME_ICON)
                if entry is not None:
                    data = reader.read_file(entry)
            finally:
                try:
                    reader.f.close()
                except Exception:                       # noqa: BLE001
                    pass
        elif spec.content_folder:
            here = Path(spec.content_folder) / VOLUME_ICON
            if here.is_file():
                data = here.read_bytes()
    except Exception as error:                          # noqa: BLE001 - an
        #  unreadable donor is not worth failing a card for; the drives simply
        #  keep whatever icons they came with.
        progress.log(f"  could not read the boot drive's volume icon: {error}")
        return None
    if data is None and config.adf_folder:
        #  A card built from floppies has no donor to take one from, and
        #  Commodore's own Workbench disk carries exactly this file.
        try:
            data = amigaos.volume_icon_from_disks(config.adf_folder)
        except Exception:                               # noqa: BLE001
            data = None
    if data is None:
        return None
    #  Every drive would otherwise claim the same square of the desktop and
    #  land on top of the others.
    try:
        return amigainfo.clear_position(data)
    except Exception:                                   # noqa: BLE001
        return data


def _give_volume_icon(volume, icon: bytes | None, label: str,
                      progress: Progress) -> None:
    """Put the card's volume icon on a drive, if it has not got one."""
    if not icon:
        return
    try:
        if volume._entry_exists(volume.root, VOLUME_ICON) is not None:
            return
        volume.write_file(volume.root, VOLUME_ICON, icon,
                          check_existing=False)
    except Exception as error:                          # noqa: BLE001 - a
        #  drive without its icon is a blemish, not a reason to lose the build.
        progress.log(f"  could not give {label} a volume icon: {error}")
        return
    progress.log(f"  {label} given the card's volume icon so it appears on "
                 f"Workbench")


def _format_empty_partitions(config: BuildConfig, handle,
                             amiga: mbr.MbrPartition, table: rdb.Rdb,
                             progress: Progress) -> None:
    """Format the partitions nothing else is going to.

    A partition with no content was left as raw sectors, and AmigaOS shows
    that as NDOS: you ask for a drive called Work, and get an icon that has to
    be formatted by hand before it can be used.  There is no sense in that for
    a file system this tool creates anyway - and on a PFS3 drive it is worse
    than an inconvenience, because the Amiga's own Format has no idea what
    PFS3 is unless the handler is already running.

    Anything already carrying a file system is left alone, so this cannot
    touch a drive imported from somewhere else.
    """
    by_name = {p.drive_name.upper(): p for p in table.partitions}
    filled = {spec.name.upper() for spec in config.amiga_partitions
              if _fills(spec)}
    boot = next((p for p in table.partitions if p.bootable), None)
    card_icon = _card_icon(config, progress)
    for spec in config.amiga_partitions:
        name = spec.name.upper()
        partition = by_name.get(name)
        if partition is None or name in filled:
            continue
        #  The boot drive belongs to the AmigaOS install, which formats it
        #  itself and would have its work thrown away here.
        if (config.install_amigaos and boot is not None
                and name == boot.drive_name.upper()):
            continue
        dostype = partition.dostype
        if not amigafs.is_ffs(dostype) and dostype not in (rdb.DOSTYPE_PFS3,
                                                           rdb.DOSTYPE_PDS3):
            continue
        offset = partition.byte_offset(table.geometry, amiga.start_bytes)
        handle.seek(offset)
        signature = handle.read(4)
        if signature[:3] == b"DOS" or signature == b"PFS\x01":
            continue
        label = spec.volume_name or partition.drive_name
        progress.step(f"Formatting {partition.drive_name}")
        volume = amigaos.make_volume(handle, offset,
                                     partition.blocks(table.geometry),
                                     label, dostype)
        _give_volume_icon(volume, card_icon, label, progress)
        volume.close()
        progress.log(f'{partition.drive_name} formatted as '
                     f'{rdb.dostype_name(dostype)}, named "{label}"')


def _check_the_system_can_boot(config: BuildConfig, progress: Progress) -> None:
    """Refuse a card whose system drive brings no operating system.

    A drive can boot and still have no Workbench: ClassicWB's carries no
    C:LoadWB, no C:IPrefs and no Version, because those are Commodore's. Put
    it on a card without the disks and the card stops at a Shell saying
    "C:Version: Unknown command".
    """
    from . import presets                         # noqa: PLC0415 - circular

    if config.install_amigaos:
        return
    for spec in config.amiga_partitions:
        if not spec.bootable or not spec.content_hdf:
            continue
        if presets.inspect_image_system(
                spec.content_hdf, spec.content_hdf_partition).needs_floppies:
            raise RuntimeError(
                f"{Path(spec.content_hdf).name} brings no Workbench of its "
                f"own - it has no C:LoadWB - so a card made from it alone "
                f"cannot boot. Choose the Workbench disk images as well and "
                f"they will fill in what it does not have.")


#  Packages that only work if a line goes into S:Startup-Sequence, and the
#  file each of them installs. A distribution that carries its own boot script
#  has that script written out verbatim, so the line never lands - and the
#  library then sits in LIBS: where something else can open it at the wrong
#  moment. PeterK's icon.library did exactly that: DefIcons asks for
#  icon.library 44, which the ROM's v40 cannot answer, so AmigaOS loaded the
#  disk copy after Workbench had already started on the ROM one, and the card
#  boot-looped on real hardware.
def _needs_the_boot_script() -> dict[str, str]:
    """Packages whose library has to be soft-kicked from S:Startup-Sequence.

    Declared on the packages, so a second one added later is covered without
    anything here changing.
    """
    return {p.key: p.boot_library for p in packages.CATALOGUE if p.boot_library}


def _drop_what_needs_the_boot_script(pairs: list[tuple[str, str]],
                                     config: "BuildConfig", fixer,
                                     progress: Progress
                                     ) -> list[tuple[str, str]]:
    """Leave out software whose startup line cannot be installed here."""
    if not getattr(fixer, "writes_its_own_startup", False):
        return pairs
    chosen = set(packages.expand(config.package_keys or []))
    unusable = {name.lower() for key, name in _needs_the_boot_script().items()
                if key in chosen}
    if not unusable:
        return pairs
    kept = [pair for pair in pairs
            if Path(pair[0]).name.lower() not in unusable]
    for key, name in _needs_the_boot_script().items():
        if key in chosen:
            progress.log(
                f"  WARNING: {packages.CATALOGUE_BY_KEY[key].label} is being "
                f"left out. It only works when a line can be added to "
                f"S:Startup-Sequence, and this drive brings its own boot "
                f"script. Installed anyway, {name} sits where something else "
                f"opens it at the wrong moment - which boot-looped a card.")
    return kept


def _follow_launchers(spec: AmigaPartitionSpec, reader, source: Path | None,
                      progress: Progress) -> list[str]:
    """Leave out what an excluded launcher was the only thing running.

    A title can be a few bytes naming the program that runs it. Leaving the
    launcher out and keeping what it names wastes the very space the exclusion
    was for, on something nothing can now reach.
    """
    if not spec.exclude:
        return list(spec.exclude or [])
    try:
        if source is not None:
            names = [p.name for p in source.iterdir()]
            offered = [c.path for c in content.discover(source)]

            def read(name: str):
                path = source / name
                return path.read_bytes() if path.is_file() else None
        else:
            top = reader.listdir()
            names = [e.name for e in top]
            offered = [c.path for c in content.discover_volume(reader)]
            by_name = {e.name.lower(): e for e in top}

            def read(name: str):
                entry = by_name.get(name.lower())
                return None if entry is None or entry.is_dir \
                    else reader.read_file(entry)
    except Exception as error:                   # noqa: BLE001 - not fatal
        progress.log(f"  could not check what the exclusions run: {error}")
        return list(spec.exclude)

    extra = content.followed(spec.exclude, read, names, offered)
    for name in extra:
        progress.log(f"  {name} left out as well: only something you removed "
                     f"ran it")
    return list(spec.exclude) + extra


def _install_content(config: BuildConfig, handle, amiga: mbr.MbrPartition,
                     table: rdb.Rdb, progress: Progress) -> None:
    """Fill partitions that were given a host directory or overlays."""
    by_name = {p.drive_name.upper(): p for p in table.partitions}
    #  Read once: it opens the donor drive, and every partition would otherwise
    #  open it again.
    card_icon = _card_icon(config, progress)
    for spec in config.amiga_partitions:
        if not _fills(spec):
            continue
        partition = by_name.get(spec.name.upper())
        if partition is None:
            progress.log(f"No partition called {spec.name}; skipping its content")
            continue
        capacity = partition.size_bytes(table.geometry)
        offset = partition.byte_offset(table.geometry, amiga.start_bytes)
        fixer = _make_fixer(config, progress)
        #  The software goes on the drive the machine boots from, and it is
        #  resolved before the drive is filled so it can take the place of an
        #  older copy already in the image - if that is what was asked for.
        credit: dict[tuple[str, str], str] = {}
        #  A drive filled from somebody else's tree brings that tree's volume
        #  icon with it. Refused here so the card's own can be written after,
        #  because this file system creates files and never overwrites them.
        if not spec.bootable and card_icon:
            fixer.displace([VOLUME_ICON])
        extra: list[tuple[str, str]] = []
        if spec.bootable or _keeps_software(spec):
            software = _software(config, progress)
            credit.update(software.credit)
            if spec.bootable:
                extra = software.here(software.resolved)
                spec = dataclasses.replace(
                    spec, overlays=software.here(spec.overlays))
            else:
                extra = software.kept_on(spec.name)
        extra = _drop_what_needs_the_boot_script(extra, config, fixer,
                                                 progress)
        _refuse_other_processors(credit, fixer, progress)
        if extra and config.replace_older_software:
            fixer.displace(_displacing(extra, credit))
        if spec.bootable:
            fixer.supersede(config.leave_out or [])
        if spec.bootable:
            #  See above: an earlier build's record is not left standing in
            #  front of this one's.
            fixer.displace([MANIFEST_PATH])
        #  The drive brings its own S:User-Startup and this file system never
        #  overwrites, so it is held back and written out again below with
        #  the packages' lines after it - otherwise FBlit, FText and Birdie
        #  go onto the card and are never run.
        if spec.bootable and _package_startup_lines(config, credit=credit):
            fixer.keep_user_startup()

        if spec.content_hdf:
            from . import presets                 # noqa: PLC0415 - circular
            #  Only when the Workbench disks are being installed as well:
            #  its installer exists to copy Commodore's files off a floppy,
            #  and taking it away without supplying them leaves a card that
            #  cannot boot at all - which is worse than one that asks.
            if (spec.bootable and config.install_amigaos
                    and presets.finishable_install(
                        spec.content_hdf, spec.content_hdf_partition)):
                #  A distribution that would otherwise boot into its own
                #  installer: it is carried out here instead.
                fixer.finish_classicwb_install()
            reader, label = amigaos.open_amiga_volume(spec.content_hdf,
                                                      spec.content_hdf_partition)
            #  Where this drive keeps its programs, so a default icon naming
            #  a bare tool can be given the path Workbench needs.
            try:
                fixer.knows_where(content.programs_by_name(reader))
            except Exception as error:                      # noqa: BLE001
                progress.log(f"  could not index the drive's programs "
                             f"({error}); default tools are left as they are")
            progress.step(f"Filling {partition.drive_name} from {label}")
            volume = amigaos.make_volume(handle, offset,
                                         partition.blocks(table.geometry),
                                         spec.volume_name or partition.drive_name,
                                         partition.dostype)
            copied, skipped = amigaos.copy_volume(
                reader, volume, "", progress, skip_existing=False,
                compat=fixer,
                exclude=_follow_launchers(spec, reader, None, progress))
            try:
                reader.f.close()
            except Exception:  # noqa: BLE001
                pass
            progress.log(f"{copied} files copied"
                         + (f", {skipped} left out" if skipped else ""))
        elif spec.content_folder:
            source = Path(spec.content_folder)
            payload, count = amigaos.tree_size(source)
            progress.step(f"Filling {partition.drive_name} from {source.name}")
            progress.log(f"{count} files, {human_size(payload)} -> "
                         f"{partition.drive_name} ({human_size(capacity)})")
            if payload > capacity * 0.97:
                raise RuntimeError(
                    f"{source.name} needs {human_size(payload)} but "
                    f"{partition.drive_name} is only {human_size(capacity)}.")
            volume = amigaos.make_volume(handle, offset,
                                         partition.blocks(table.geometry),
                                         spec.volume_name or partition.drive_name,
                                         partition.dostype)
            copied, renamed = amigaos.install_tree(
                volume, source, "", progress, compat=fixer,
                exclude=_follow_launchers(spec, None, source, progress))
            progress.log(f"{copied} files copied"
                         + (f", {renamed} renamed for AmigaDOS" if renamed else ""))
        elif _keeps_software(spec):
            progress.step(f"Putting the software kept on "
                          f"{partition.drive_name} onto it")
            volume = amigaos.make_volume(handle, offset,
                                         partition.blocks(table.geometry),
                                         spec.volume_name or partition.drive_name,
                                         partition.dostype)
        else:
            #  Overlay-only partitions are handled where they were installed.
            continue
        if spec.bootable and config.install_amigaos:
            _add_missing_system(config, volume, fixer, progress)
        if extra:
            spec = dataclasses.replace(spec,
                                       overlays=list(spec.overlays) + extra)
        #  The drive and the disks have had their turn; what follows is the
        #  packages writing the very files those were refused for.
        fixer.stop_displacing()
        ordered = _layered_first(list(spec.overlays), credit)
        beaten = _settle_clashes(ordered, credit, fixer, progress)
        spec = dataclasses.replace(
            spec, overlays=[p for p in ordered if p not in beaten])
        landings = Landings()
        _apply_overlays(volume, spec, fixer, progress, landings)
        if spec.bootable:
            #  Everything the floppy install does once the files are on:
            #  without these the software went on and had no icons, and
            #  nothing that needed a startup line ever ran.
            _give_drawers_icons(volume, spec, config, progress)
            _write_user_startup(volume, config, progress,
                                fixer.kept_user_startup, fixer.boot_scripts,
                                credit)
            _write_manifest(volume, config, list(spec.overlays), credit,
                            progress, landings)
            #  Only the drive the machine boots from: Games and Demos were
            #  each being given their own copy of the display-switching
            #  scripts, which belong in the system drive's S: and nowhere.
            fixer.finish(volume, progress)
        else:
            if _keeps_software(spec):
                _give_drawers_icons(volume, spec, config, progress)
            _give_volume_icon(volume, card_icon,
                              spec.volume_name or spec.name, progress)
        volume.close()
        progress.log(fixer.summary())


def partition_layout(config: BuildConfig, total_size: int
                     ) -> tuple[mbr.MbrPartition | None,
                                mbr.MbrPartition | None]:
    """Where the boot partition and the Amiga partition sit on a card.

    The boot partition is absent on a card for an Amiga controller, which
    reads a Rigid Disk Block at block 0 and has no use for an MBR. The Amiga
    partition is absent when the card is boot-only: claiming the rest of the
    card and leaving it unformatted would be worse than useless, because the
    space is spoken for and AmigaDOS offers to initialise a drive nobody
    asked for.
    """
    total_sectors = total_size // SECTOR
    if config.amiga_only:
        return None, mbr.MbrPartition(0, 0x00, mbr.TYPE_AMIGA, 0, total_sectors)
    boot_start = DEFAULT_BOOT_START
    boot_sectors = align_up(config.boot_size, MIB) // SECTOR
    amiga_start = align_up(boot_start + boot_sectors, MIB // SECTOR)
    if amiga_start >= total_sectors and not config.boot_only:
        raise RuntimeError("the boot partition does not leave room for an Amiga partition")
    if boot_start + boot_sectors > total_sectors:
        raise RuntimeError("the boot partition does not fit on this card")
    boot = mbr.MbrPartition(0, 0x80, mbr.TYPE_FAT32_LBA, boot_start, boot_sectors)
    amiga = None if config.boot_only else mbr.MbrPartition(
        1, 0x00, mbr.TYPE_AMIGA, amiga_start, total_sectors - amiga_start)
    return boot, amiga


def _write_partition_table(handle, config: BuildConfig, total_size: int,
                           progress: Progress
                           ) -> tuple[mbr.MbrPartition, mbr.MbrPartition | None]:
    """The MBR, and where the two partitions sit in it."""
    boot, amiga = partition_layout(config, total_size)
    if config.amiga_only:
        #  No MBR at all: the whole device is the Amiga partition and nothing
        #  precedes it.
        progress.step("Laying the card out for an Amiga controller")
        progress.log("No MBR: the Rigid Disk Block starts at block 0, which is "
                     "where an Amiga IDE or SCSI controller looks for it.")
        progress.log(f"Amiga drives: {human_size(total_size)}, the whole card")
        #  Wipe anything at the head that a controller might read instead.
        handle.seek(0)
        handle.write(b"\0" * (DEFAULT_BOOT_START * SECTOR))
        return None, amiga

    progress.step("Creating the partition table")
    #  Wipe any stale table and filesystem signatures at the head of the card.
    handle.seek(0)
    handle.write(b"\0" * (DEFAULT_BOOT_START * SECTOR))
    mbr.write_table(handle, [p for p in (boot, amiga) if p is not None],
                    disk_id=0x50495354)  # 'PIST'
    progress.log(f"1: FAT32 boot  {human_size(boot.size_bytes)} at sector "
                 f"{boot.start_lba}")
    if amiga is None:
        free = (total_size // SECTOR - boot.end_lba) * SECTOR
        progress.log(f"   no Amiga partition: {human_size(free)} left "
                     f"unclaimed for another storage device")
    else:
        progress.log(f"2: Amiga 0x76  {human_size(amiga.size_bytes)} at sector "
                     f"{amiga.start_lba}")
    return boot, amiga


def _write_image(config: BuildConfig, handle, target_size: int,
                 progress: Progress) -> None:
    source = imgsrc.inspect(config.source_image)
    progress.step(f"Writing {source.path.name} to the card")
    progress.log(source.description)
    needed = source.write_size
    if needed and needed > target_size:
        raise RuntimeError(
            f"The image needs {human_size(needed)} but the target is only "
            f"{human_size(target_size)}."
        )
    stream, proc = imgsrc.open_stream(source)
    try:
        handle.seek(0)
        written = copy_stream(stream, handle, needed, progress)
        progress.log(f"Wrote {human_size(written)}")
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass
        if proc is not None:
            proc.wait()
    handle.flush()
    os.fsync(handle.fileno())


#  File system signatures that can appear at block 0 of a bare, single-partition
#  hard disk image (one with no Rigid Disk Block in front of it).
BARE_SIGNATURES = {
    b"DOS\x00": rdb.DOSTYPE_OFS, b"DOS\x01": rdb.DOSTYPE_FFS,
    b"DOS\x02": rdb.DOSTYPE_OFS_INTL, b"DOS\x03": rdb.DOSTYPE_FFS_INTL,
    b"DOS\x04": rdb.DOSTYPE_OFS_DC, b"DOS\x05": rdb.DOSTYPE_FFS_DC,
    b"PFS\x03": rdb.DOSTYPE_PFS3, b"PDS\x03": rdb.DOSTYPE_PDS3,
    b"SFS\x00": rdb.DOSTYPE_SFS0,
}


@dataclasses.dataclass(frozen=True)
class Drive:
    """One Amiga drive inside an image, described well enough to choose it."""

    name: str                       # the device name, DH0 and so on
    volume: str                     # the label Workbench shows, if readable
    size: int                       # bytes
    filesystem: str                 # PFS3, FFS-INTL, ...
    bootable: bool

    @property
    def whole_image(self) -> bool:
        """A bare file system with no partition table: the file is the drive."""
        return not self.name

    @property
    def label(self) -> str:
        """What to show in a list: the drive, its volume and how big it is."""
        parts = [self.name or "The whole image"]
        if self.volume and self.volume.upper() != self.name.upper():
            parts.append(f'"{self.volume}"')
        parts.append(human_size(self.size))
        parts.append(self.filesystem)
        if self.bootable:
            parts.append("bootable")
        return "  -  ".join((parts[0], ", ".join(parts[1:])))


def list_drives(path: str | Path) -> list[Drive]:
    """The Amiga drives an image holds, for picking one to import.

    Reading the volume label means opening each file system, which can fail on
    a drive that was never formatted; that is reported as a drive with no
    label rather than losing the whole list.
    """
    try:
        handle = open(path, "rb")
    except OSError:
        return []
    with handle:
        located = find_rdb(handle)
        if located is None:
            #  No partition table.  A bare file system is still one drive -
            #  ClassicWB and plenty of older .hdf files are exactly this - and
            #  answering "nothing here" would leave the caller thinking no
            #  image had been chosen at all.
            try:
                volume, _label = amigaos.open_amiga_volume(path)
            except Exception:                     # noqa: BLE001 - best effort
                return []
            dostype = ("PFS3" if isinstance(volume, pfs3.Pfs3Volume)
                       else "FFS/OFS")
            try:
                size = Path(path).stat().st_size
            except OSError:
                size = 0
            return [Drive("", getattr(volume, "name", ""), size, dostype, False)]
        base, table = located
        drives: list[Drive] = []
        for part in table.partitions:
            volume = ""
            try:
                offset = part.byte_offset(table.geometry, base)
                if part.dostype in (rdb.DOSTYPE_PFS3, rdb.DOSTYPE_PDS3):
                    volume = pfs3.Pfs3Volume(handle, offset).name
                else:
                    #  FFS puts its root block in the middle of the partition,
                    #  so the size has to be the partition's.  Left to work it
                    #  out from the file, a drive inside a card image lands on
                    #  the wrong block and reads back as an empty volume.
                    volume = amigafs.Volume(handle, offset,
                                            part.blocks(table.geometry),
                                            part.reserved_blocks).name
            except Exception:                     # noqa: BLE001 - best effort
                volume = ""
            drives.append(Drive(part.drive_name, volume,
                                part.size_bytes(table.geometry),
                                part.dostype_name, part.bootable))
        return drives


#  MBR partition types worth naming when an image holds no Amiga drive.
LINUX_PARTITION = 0x83
LINUX_SWAP = 0x82


def why_no_drives(path: str | Path) -> str:
    """Explain an image that offers no Amiga drive, for the drive chooser.

    "No Amiga drive found" is true of a PiMiga download and thoroughly
    unhelpful: it is the file everyone reaches for first, and the reason it
    holds no Amiga drive - its drives are folders inside a Linux root
    partition - is the one thing the user needs told.
    """
    try:
        handle = open(path, "rb")
    except OSError as error:
        return f"Cannot read this file: {error}"
    with handle:
        if find_rdb(handle) is not None:
            return ""
        try:
            parts = [p for p in mbr.read_table(handle) if not p.empty]
        except (ValueError, OSError):
            parts = []
        if any(p.type_id == mbr.TYPE_AMIGA for p in parts):
            return ("This card image has an Amiga partition, but no Rigid "
                    "Disk Block could be read inside it.")
        if any(p.type_id in (LINUX_PARTITION, LINUX_SWAP) for p in parts):
            return ("This is a Linux system image, not an Amiga drive. A "
                    "PiMiga download is a Raspberry Pi system that runs an "
                    "emulator, and its Amiga drives are ordinary folders "
                    "inside its Linux root partition - mount that partition "
                    "and point the PiMiga folder source at disks/ instead.")
        if parts:
            return ("This image has a partition table, but none of it is an "
                    "Amiga drive.")
        return ("No partition table and no Amiga file system: this file "
                "cannot be used as an Amiga drive.")


def find_rdb(handle) -> tuple[int, "rdb.Rdb"] | None:
    """Locate a Rigid Disk Block in an open image.

    Handles both shapes we care about: a bare ``.hdf`` whose block 0 is the RDB,
    and a whole card image (a PiMiga download, or a backup of a card) where the
    RDB lives at the start of the 0x76 partition.
    """
    try:
        return 0, rdb.Rdb.read(handle, 0)
    except (ValueError, OSError):
        pass
    try:
        parts = mbr.read_table(handle)
    except (ValueError, OSError):
        return None
    for part in parts:
        if part.type_id != mbr.TYPE_AMIGA or part.empty:
            continue
        try:
            return part.start_bytes, rdb.Rdb.read(handle, part.start_bytes)
        except (ValueError, OSError):
            continue
    return None


#  How much of an image is read to tell what it is: the RDB may sit in any of
#  the first sixteen blocks, and the MBR is the first.
SNIFF_BYTES = rdb.RDB_SEARCH_BYTES


class ImageKind(enum.Enum):
    CARD = "card"       # a whole card: a partition table and its partitions
    DRIVE = "drive"     # the Amiga drive alone: an RDB, or one file system


def image_kind(path: str | Path) -> ImageKind | None:
    """Whether a file is a whole card or an Amiga drive, read off its start.

    The two are written differently - a card as it is, a drive with a boot
    partition built around it - and which one a download is cannot be told
    from its name: PiMiga is an .img, and so is many an HstWB drive. So the
    file says, compressed or not, and None means it says neither.
    """
    source = imgsrc.inspect(path)
    stream, proc = imgsrc.open_stream(source)
    try:
        head = stream.read(SNIFF_BYTES)
    finally:
        stream.close()
        if proc is not None:
            proc.kill()
            proc.wait()
    if rdb.has_rigid_disk_block(head) \
            or BARE_SIGNATURES.get(head[:4]) is not None:
        return ImageKind.DRIVE
    try:
        parts = mbr.read_table(io.BytesIO(head))
    except (ValueError, OSError):
        return None
    return ImageKind.CARD if any(not p.empty for p in parts) else None


@dataclasses.dataclass
class HdfInfo:
    """What we learned about an Amiga hard disk image before writing it."""

    path: Path
    size: int
    table: "rdb.Rdb | None"
    compression: str = "none"
    bare_dostype: int | None = None   # set when the file is a single partition
    source_offset: int = 0            # where the Amiga drive starts in the file
    source_length: int = 0            # how much of the file to copy
    from_card_image: bool = False

    @property
    def description(self) -> str:
        if self.from_card_image:
            names = ", ".join(p.drive_name for p in self.table.partitions) \
                if self.table else "?"
            return (f"{self.path.name} - card image; taking its "
                    f"{human_size(self.source_length)} Amiga drive "
                    f"({names})")
        if self.table is None and self.bare_dostype is not None:
            return (f"{self.path.name} - {human_size(self.size)}, single "
                    f"{rdb.dostype_name(self.bare_dostype)} partition with no RDB "
                    f"(one will be created around it)")
        if self.table is None:
            return f"{self.path.name} - {human_size(self.size)}, no RDB found"
        names = ", ".join(p.drive_name for p in self.table.partitions)
        drivers = ", ".join(rdb.dostype_name(f.dostype) for f in self.table.filesystems)
        text = f"{self.path.name} - {human_size(self.size)}, partitions: {names or 'none'}"
        if drivers:
            text += f"; file systems in RDB: {drivers}"
        return text


def inspect_hdf(path: str | Path) -> HdfInfo:
    """Read the RDB out of an .hdf without reading the whole (often huge) file."""
    path = Path(path)
    source = imgsrc.inspect(path)
    size = source.write_size or path.stat().st_size
    table = None
    bare = None
    offset = 0
    length = size
    from_card = False
    if source.compression == "none":
        with open(path, "rb") as handle:
            located = find_rdb(handle)
            if located is not None:
                offset, table = located
                if offset:
                    from_card = True
                    #  Copy only the 0x76 partition, not the whole card.
                    parts = mbr.read_table(handle)
                    part = next(p for p in parts
                                if p.type_id == mbr.TYPE_AMIGA and not p.empty
                                and p.start_bytes == offset)
                    length = min(part.size_bytes, size - offset)
            else:
                try:
                    handle.seek(0)
                    bare = BARE_SIGNATURES.get(handle.read(4))
                except OSError:
                    bare = None
    return HdfInfo(path, size, table, source.compression, bare,
                   source_offset=offset, source_length=length,
                   from_card_image=from_card)


def geometry_dividing(blocks: int) -> rdb.Geometry:
    """Pick a drive geometry whose cylinder size divides ``blocks`` exactly.

    Wrapping a bare file system image means declaring a partition of precisely
    the same number of blocks: the image's own bitmap describes that many and no
    more, so a partition rounded up to the next cylinder would leave AmigaOS
    believing in blocks the file system knows nothing about.  Since RDB
    partitions must start and end on cylinder boundaries, we choose the
    geometry to fit the image rather than the other way round.
    """
    candidates = [(16, 128), (16, 63), (8, 32), (4, 32), (2, 32),
                  (1, 32), (1, 16), (1, 8), (1, 4), (1, 2), (1, 1)]
    for heads, sectors in candidates:
        if blocks % (heads * sectors) == 0:
            return rdb.Geometry(heads=heads, sectors=sectors)
    return rdb.Geometry(heads=1, sectors=1)


def _write_bare_hdf(config: BuildConfig, handle, amiga: mbr.MbrPartition,
                    info: HdfInfo, progress: Progress) -> None:
    """Write a single-partition image and build an RDB around it.

    Images like the ClassicWB ``System_*.hdf`` files are a bare file system with
    no partition table at all.  Emu68 hands the whole 0x76 partition to AmigaOS
    as a drive and looks for a Rigid Disk Block at its start, so such an image
    has to be moved aside and described by an RDB we generate.
    """
    dostype = info.bare_dostype or rdb.DOSTYPE_FFS_INTL
    blocks = info.size // rdb.BLOCK
    if info.size % rdb.BLOCK:
        raise RuntimeError(f"{info.path.name} is not a whole number of 512-byte blocks")

    geometry = geometry_dividing(blocks)
    cyl_blocks = geometry.cyl_blocks
    first_cyl = max(1, -(-RDB_RESERVED_BLOCKS // cyl_blocks))
    image_cyls = blocks // cyl_blocks
    data_offset = amiga.start_bytes + first_cyl * cyl_blocks * rdb.BLOCK
    needed = first_cyl * cyl_blocks * rdb.BLOCK + info.size

    progress.step("Wrapping the hard disk image in a Rigid Disk Block")
    progress.log(f"{info.path.name} holds a bare {rdb.dostype_name(dostype)} "
                 f"file system; creating an RDB around it")
    if needed > amiga.size_bytes:
        raise RuntimeError(
            f"The image plus its RDB needs {human_size(needed)} but the Amiga "
            f"partition is only {human_size(amiga.size_bytes)}."
        )

    name = config.amiga_partitions[0].name if config.amiga_partitions else "DH0"
    partition = rdb.Partition(
        drive_name=name, low_cyl=first_cyl, high_cyl=first_cyl + image_cyls - 1,
        dostype=dostype, bootable=True, boot_priority=0)
    table = rdb.Rdb(
        geometry=geometry,
        partitions=[partition],
        filesystems=_filesystem_drivers(config, [partition], progress),
        cylinders=first_cyl + image_cyls,
        rdb_blocks_hi=min(RDB_RESERVED_BLOCKS, first_cyl * cyl_blocks) - 1,
    )
    table.write(handle, amiga.start_bytes)
    for line in table.describe().splitlines():
        progress.log(line)

    progress.step("Writing the Amiga hard disk image")
    source = imgsrc.inspect(info.path)
    stream, proc = imgsrc.open_stream(source)
    try:
        handle.seek(data_offset)
        written = copy_stream(stream, handle, info.size, progress)
        progress.log(f"Wrote {human_size(written)} as {name}")
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass
        if proc is not None:
            proc.wait()


def _write_hdf(config: BuildConfig, handle, amiga: mbr.MbrPartition,
               progress: Progress) -> None:
    """Stream an Amiga hard disk image into the 0x76 partition."""
    info = inspect_hdf(config.hdf_image)
    progress.step("Writing the Amiga hard disk image")
    progress.log(info.description)
    if info.table is None:
        if info.bare_dostype is None:
            raise RuntimeError(
                f"{info.path.name} has neither a Rigid Disk Block nor a "
                f"recognisable Amiga file system at its start, so it cannot be "
                f"used as an Amiga hard disk image."
            )
        _write_bare_hdf(config, handle, amiga, info, progress)
        return
    for line in info.table.describe().splitlines():
        progress.log(line)
    payload = info.source_length or info.size
    if payload > amiga.size_bytes:
        raise RuntimeError(
            f"The hard disk image needs {human_size(payload)} but the Amiga "
            f"partition is only {human_size(amiga.size_bytes)}. Use a larger card "
            f"or a smaller boot partition."
        )
    source = imgsrc.inspect(config.hdf_image)
    stream, proc = imgsrc.open_stream(source)
    try:
        if info.source_offset:
            progress.log(f"Skipping to the Amiga drive at "
                         f"{human_size(info.source_offset)} into the image")
            _skip(stream, info.source_offset, progress)
        handle.seek(amiga.start_bytes)
        written = copy_stream(stream, handle, payload, progress, limit=payload)
        progress.log(f"Wrote {human_size(written)} into the Amiga partition")
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass
        if proc is not None:
            proc.wait()


def _build_hdf_output(config: BuildConfig, handle, size: int,
                      progress: Progress) -> None:
    """Produce a bare Amiga hard disk image: an RDB and its partitions, no MBR.

    The result is what WinUAE, FS-UAE and this tool's own import mode all call
    an ``.hdf`` - useful on its own, and the natural way to build an Amiga drive
    once and write it to several cards later.
    """
    progress.step("Creating the Amiga hard disk image")
    table = _build_rdb(config, size // SECTOR, progress)
    table.write(handle, 0)
    for line in table.describe().splitlines():
        progress.log(line)
    amiga = mbr.MbrPartition(0, 0, mbr.TYPE_AMIGA, 0, size // SECTOR)
    if config.install_amigaos and not _boot_drive_is_filled(config):
        _install_amigaos(config, handle, amiga, table, progress)
    if any(_fills(p) for p in config.amiga_partitions):
        _install_content(config, handle, amiga, table, progress)
    _format_empty_partitions(config, handle, amiga, table, progress)
    check_and_repair(handle, 0, size, config, progress)


def _skip(stream, count: int, progress: Progress) -> None:
    """Advance a stream by ``count`` bytes, seeking when the stream allows it."""
    try:
        if stream.seekable():
            stream.seek(count)
            return
    except (AttributeError, OSError):
        pass
    remaining = count
    while remaining > 0:
        progress.check_cancelled()
        chunk = stream.read(min(4 * MIB, remaining))
        if not chunk:
            raise RuntimeError("the image ended before the Amiga drive began")
        remaining -= len(chunk)


def check_and_repair(handle, offset: int, capacity: int, config: BuildConfig,
                     progress: Progress) -> None:
    """Analyse the RDB now on the card and apply safe compatibility fixes."""
    try:
        table = rdb.Rdb.read(handle, offset)
    except (ValueError, OSError) as error:
        progress.log(f"Could not re-read the RDB to check it: {error}")
        return

    #  A written-in system keeps its own drivers, which are right for it; what
    #  it cannot know is which screen this machine is watched on.
    if config.patch_display:
        progress.step("Adapting the display setup on the card")
        postwrite.adapt_display(handle, offset, table, config.rtg_display,
                                progress)

    progress.step("Checking the Amiga drive for PiStorm compatibility")
    findings = hdfcheck.analyse(table, capacity)
    if not findings:
        progress.log("No compatibility problems found.")
        return
    for finding in findings:
        progress.log(f"  {finding}")
    progress.log(hdfcheck.summarise(findings))

    blocking = hdfcheck.blocking(findings)
    if not config.repair_rdb:
        if blocking:
            raise RuntimeError(
                "This image is not usable on Emu68: "
                + "; ".join(f.message for f in blocking))
        progress.log("Automatic repair is switched off; leaving the RDB as it is.")
        return

    donors = _filesystem_drivers(config, table.partitions, progress) \
        if config.pfs3_binary else []
    actions = hdfcheck.repair(table, capacity, donors)
    for action in actions:
        progress.log(f"  fixed: {action}")
    if actions:
        table.write(handle, offset)
        progress.log(f"Rewrote the RDB with {len(actions)} correction"
                     f"{'s' if len(actions) != 1 else ''}.")
    after = hdfcheck.analyse(table, capacity)
    fatal = hdfcheck.blocking(after, after_repair=True)
    if fatal:
        raise RuntimeError(
            "This image still cannot be used on Emu68: "
            + "; ".join(f.message for f in fatal))
    for finding in hdfcheck.unresolved(after):
        progress.log(f"STILL A PROBLEM: {finding.partition or 'drive'} "
                     f"{finding.message}")
    if hdfcheck.unresolved(after):
        progress.log("Supply the missing file system handler (a pfs3aio binary, "
                     "or another image containing one) and build again, or add "
                     "it from HDToolBox on the Amiga.")


def _expand(handle, config: BuildConfig, target_size: int, progress: Progress) -> None:
    """Grow the 0x76 partition into unused space and add a partition there.

    Growing an existing Amiga partition would leave its file system describing a
    smaller disk than it now occupies, so instead we hand the reclaimed space to
    a brand new partition that the user formats on the Amiga.  Nothing already
    on the card is touched.
    """
    parts = mbr.read_table(handle)
    amiga = _find_amiga_partition(parts)
    if amiga is None:
        progress.log("No 0x76 partition found; nothing to expand.")
        return
    total_sectors = target_size // SECTOR
    free_sectors = total_sectors - amiga.end_lba
    if free_sectors < 64 * MIB // SECTOR:
        progress.log(f"Only {human_size(free_sectors * SECTOR)} unused; not expanding.")
        return

    progress.step("Expanding the Amiga drive into unused space")
    try:
        table = rdb.Rdb.read(handle, amiga.start_bytes)
    except ValueError as error:
        progress.log(f"Cannot expand: {error}")
        return

    old_end = amiga.end_lba
    amiga.sector_count = total_sectors - amiga.start_lba
    mbr.write_table(handle, parts)
    progress.log(f"0x76 partition grown from {human_size((old_end - amiga.start_lba) * SECTOR)}"
                 f" to {human_size(amiga.size_bytes)}")

    geometry = table.geometry
    new_cylinders = amiga.size_bytes // geometry.cyl_bytes
    first_free = max((p.high_cyl for p in table.partitions), default=0) + 1
    if first_free >= new_cylinders:
        progress.log("No whole cylinders left over; partition table unchanged.")
        return

    specs = config.extra_partitions or []
    if not specs:
        progress.log("No extra partitions requested.")
        table.cylinders = new_cylinders
        table.write(handle, amiga.start_bytes)
        return

    table.cylinders = new_cylinders
    used_names = {p.drive_name.upper() for p in table.partitions}
    cursor = first_free
    added: list[rdb.Partition] = []
    for index, spec in enumerate(specs):
        if cursor >= new_cylinders:
            progress.log(f"No room left for {spec.name}; skipped.")
            continue
        name = spec.name.upper() or "DH1"
        if spec.dostype.upper().startswith(("PFS", "PDS")) \
                and not config.pfs3_binary \
                and rdb.parse_dostype(spec.dostype) not in {
                    f.dostype for f in table.filesystems}:
            progress.log(f"{name} would use PFS3 and the drive has no PFS3 "
                         f"handler; skipped. Point to a pfs3aio file.")
            continue
        if name in used_names:
            replacement = next((f"DH{n}" for n in range(10)
                                if f"DH{n}" not in used_names), None)
            if replacement is None:
                progress.log(f"No free device name for {name}; skipped.")
                continue
            progress.log(f"{name} is taken; using {replacement} instead")
            name = replacement
        last = index == len(specs) - 1
        if spec.size is None or last and spec.size is None:
            high = new_cylinders - 1
        else:
            cylinders = -(-spec.size // geometry.cyl_bytes)
            high = min(cursor + cylinders - 1, new_cylinders - 1)
        if high < cursor:
            progress.log(f"No room left for {name}; skipped.")
            continue
        partition = rdb.Partition(
            drive_name=name, low_cyl=cursor, high_cyl=high,
            dostype=rdb.parse_dostype(spec.dostype),
            bootable=spec.bootable, boot_priority=spec.boot_priority)
        table.partitions.append(partition)
        added.append(partition)
        used_names.add(name)
        cursor = high + 1

    #  Any handler these new partitions need must be in the RDB as well.
    needed = [p for p in added if p.dostype not in hdfcheck.ROM_DOSTYPES]
    if needed and config.pfs3_binary:
        for handler in _filesystem_drivers(config, added, progress):
            if handler.dostype not in {f.dostype for f in table.filesystems}:
                table.filesystems.append(handler)

    table.write(handle, amiga.start_bytes)
    for partition in added:
        progress.log(f"Added {partition.drive_name}: "
                     f"{human_size(partition.size_bytes(geometry))} "
                     f"{rdb.dostype_name(partition.dostype)} - format it on the Amiga")


# ------------------------------------------------------------------- entry


#  How far into a drive the commands every scsi.device answers can reach:
#  io_Offset is a count of bytes in 32 bits.  Beyond it PFS3 needs TD64, NSD
#  or direct SCSI, and the driver in an A600's or A1200's ROM has those only
#  from Kickstart 3.1.4 (V46).  With an older one the file system cannot reach
#  a drive past the line and the Amiga calls it uninitialised.
TD32_REACH = 1 << 32
LARGE_DRIVE_KICKSTART = 46


@dataclasses.dataclass(frozen=True)
class IdeReach:
    """Whether a drive on an Amiga's own IDE port can be read to its end.

    ``kickstart`` is the Kickstart that runs the drive where it is known -
    the one Emu68 maps - and None where it is the ROM on the board, which
    nothing here can see and which may be the oldest the machine came with.
    """

    machine: machines.Machine
    beyond: tuple[str, ...]          # drives reaching past the first 4 GB
    boot: str
    boot_end: int                    # where the bootable drive ends, in bytes
    kickstart: int | None

    @property
    def rom_reaches(self) -> bool:
        return self.kickstart is not None \
            and self.kickstart >= LARGE_DRIVE_KICKSTART

    @property
    def needs_driver(self) -> bool:
        """Whether the drive has to bring the scsi.device that reaches."""
        return bool(self.beyond) and not self.rom_reaches

    @property
    def driver(self) -> str:
        """Where on the drive AmigaOS 3.2's LoadModule looks for it."""
        return f"Devs/{self.machine.amiga_model}/scsi.device"

    def problems(self, carries_driver: bool | None) -> list[str]:
        """What stops the drive being read to its end; None is not known yet."""
        if not self.needs_driver:
            return []
        problems = []
        if self.boot_end > TD32_REACH:
            #  The driver is loaded from the bootable drive, so the old one
            #  has to be able to read all of it first.
            problems.append(
                f"{self.boot} ends {human_size(self.boot_end)} into the "
                f"drive, but the {self.machine.label}'s own Kickstart reads "
                f"its IDE port only as far as the first 4 GB, so it could "
                f"not start {self.boot} to load a driver that reaches "
                f"further. Keep {self.boot} within the first 4 GB.")
        if carries_driver is False:
            model = self.machine.amiga_model
            problems.append(
                f"{_listed(self.beyond)} {'lies' if len(self.beyond) == 1 else 'lie'} "
                f"past the first 4 GB of the {self.machine.label}'s IDE "
                f"drive, which its own Kickstart cannot reach. AmigaOS 3.2's "
                f"scsi.device can: put it in samples/drivers/{model} (it is "
                f"on the 3.2 CD's Modules{model}_3.2 disk), install from the "
                f"AmigaOS 3.2 CD, or keep every drive within the first 4 GB.")
        return problems

    def summary(self) -> str:
        """The requirement as it stands for this drive, for the build log."""
        if not self.beyond:
            return ("Every drive lies within the first 4 GB of the IDE "
                    "drive, which any Kickstart's scsi.device reaches.")
        where = f"{_listed(self.beyond)} reach past the first 4 GB of the " \
                f"IDE drive"
        if self.rom_reaches:
            return (f"{where}; Kickstart V{self.kickstart}'s own scsi.device "
                    f"reaches them.")
        return (f"{where}, beyond the {self.machine.label}'s own Kickstart "
                f"before 3.1.4: a scsi.device that reaches them is on "
                f"{self.boot} as {self.driver}, and LoadModule puts it in "
                f"place at boot.")


def _listed(names: tuple[str, ...]) -> str:
    return names[0] if len(names) == 1 \
        else f"{', '.join(names[:-1])} and {names[-1]}"


def ide_reach(config: BuildConfig, kickstart_version: int | None,
              total_bytes: int | None = None) -> IdeReach | None:
    """How far a new drive for an Amiga's own IDE port reaches; None if not one.

    Laid out exactly as the build will lay it out, over ``total_bytes`` - the
    card - or the image size asked for.
    """
    from . import machines                                   # noqa: PLC0415
    machine = machines.MACHINES_BY_KEY.get(config.machine_key or "a1200")
    if machine is None or not machine.ide_port or not config.amiga_only \
            or config.mode is not BuildMode.FRESH \
            or not config.amiga_partitions:
        return None
    geometry = rdb.Geometry()
    try:
        parts = rdb.layout(geometry,
                           (total_bytes or config.image_size) // rdb.BLOCK,
                           [(spec.name, spec.size, 0)
                            for spec in config.amiga_partitions],
                           reserved_blocks=RDB_RESERVED_BLOCKS)
    except ValueError:
        return None                     # what does not fit is refused already
    ends = [(spec, (part.high_cyl + 1) * geometry.cyl_bytes)
            for spec, part in zip(config.amiga_partitions, parts)]
    boot, boot_end = next(((spec, end) for spec, end in ends if spec.bootable),
                          ends[0])
    return IdeReach(machine,
                    tuple(spec.name for spec, end in ends if end > TD32_REACH),
                    boot.name, boot_end, kickstart_version)


def _drive_kickstart(config: BuildConfig, workdir: Path) -> int | None:
    """The Kickstart that runs a drive for the IDE port, where it is known.

    Behind a PiStorm it is the one Emu68 maps: the boot card's, or else the
    one on the AmigaOS disc.  Anywhere else it is the ROM on the board,
    which nothing here can see.
    """
    from . import amigacd, machines                           # noqa: PLC0415
    if not (config.amiga_only and config.on_a_pistorm()):
        return None
    if config.kickstart_path and Path(config.kickstart_path).is_file():
        return kickstart.identify(config.kickstart_path,
                                  config.kickstart_key or None).version
    if config.os_cd:
        machine = machines.MACHINES_BY_KEY.get(
            config.machine_key or "a1200", machines.MACHINES_BY_KEY["a1200"])
        rom = amigacd.kickstart_on_disc(amigacd.identify(config.os_cd),
                                        machine, workdir / "kickstart")
        return rom.version if rom is not None else None
    return None


def _bring_ide_driver(config: BuildConfig, workdir: Path, progress: Progress,
                      total: int) -> BuildConfig:
    """Give a drive the IDE driver its machine's own Kickstart lacks.

    Whatever runs the drive has to reach all of it.  An AmigaOS 3.2 install
    from the CD brings the driver in its own Kickstart modules; any other
    system is given the copy from the samples folder, every model's, and
    LoadModule to put it in place at boot.
    """
    reach = ide_reach(config, _drive_kickstart(config, workdir), total)
    if reach is None:
        return config
    boot = next((spec for spec in config.amiga_partitions if spec.bootable),
                None)
    staged = Path(boot.content_folder) if boot and boot.content_folder \
        else None
    if not reach.needs_driver or (staged is not None
                                  and (staged / reach.driver).is_file()):
        progress.log(reach.summary())
        return config
    from . import presets                         # noqa: PLC0415 - circular
    drivers = presets.find_ide_drivers()
    problems = reach.problems(reach.machine.amiga_model in drivers)
    if problems:
        raise RuntimeError(" ".join(problems))
    overlays = [(str(path), f"Devs/{model}")
                for model, path in sorted(drivers.items())]
    loaders = [package.key for package in packages.CATALOGUE
               if package.loads_modules]
    progress.log(reach.summary())
    return dataclasses.replace(
        config,
        package_keys=list(config.package_keys)
        + [key for key in loaders if key not in config.package_keys],
        amiga_partitions=[
            dataclasses.replace(spec, overlays=list(spec.overlays) + overlays)
            if spec is boot else spec for spec in config.amiga_partitions])


def _prepare_os_cd(config: BuildConfig, workdir: Path,
                   progress: Progress) -> BuildConfig:
    """Stage AmigaOS from its CD, with its BoingBags on top.

    The result is a directory tree that looks exactly like the finished system
    drive, and it is handed to the rest of the build as the boot partition's
    content.  Everything is layered here, on Linux, rather than on the Amiga
    volume: the volume writer creates files and never overwrites them, so the
    last copy has to be the winner *before* anything is written.
    """
    from . import amigacd, machines                           # noqa: PLC0415

    match = amigacd.identify(config.os_cd)
    if match.release is None:
        raise RuntimeError(
            f"{Path(config.os_cd).name} is not an AmigaOS "
            f"{amigacd.release_names()} CD "
            f"(its volume is \"{match.volume_name}\").")
    if not match.usable:
        missing = ", ".join(layer.label for layer in match.missing
                            if layer.required)
        raise RuntimeError(
            f"{Path(config.os_cd).name} is missing {missing}, which an install "
            f"cannot be built without.")

    machine = machines.MACHINES_BY_KEY.get(config.machine_key or "a1200",
                                           machines.MACHINES_BY_KEY["a1200"])
    accelerator = machines.Accelerator(config.accelerator)
    card_cpu = machines.Cpu(config.accelerator_cpu) \
        if config.accelerator_cpu else None
    #  A Kickstart file is the Kickstart only where something loads it, and
    #  Emu68 does.  A machine running from the chip on its board has whatever
    #  is soldered to it: a file chosen here says nothing about that, so it
    #  is not taken as the answer - and the release is installed for the
    #  oldest ROM it runs on, which is the one that cannot be assumed away.
    soft_loaded = (accelerator is machines.Accelerator.PISTORM
                   and not config.amiga_only)
    rom_version = None
    if soft_loaded and not config.kickstart_path and config.install_emu68:
        carried = amigacd.kickstart_on_disc(match, machine,
                                            workdir / "kickstart")
        if carried is not None:
            progress.log(f"No Kickstart was chosen, so the one on the disc "
                         f"is used: {carried.name}")
            config = dataclasses.replace(
                config, kickstart_path=str(carried.path), kickstart_key="")
    if soft_loaded and config.kickstart_path \
            and Path(config.kickstart_path).is_file():
        info = kickstart.identify(config.kickstart_path, config.kickstart_key)
        rom_version = info.version
    problems = amigacd.requirements(match.release, machine, accelerator,
                                    card_cpu=card_cpu,
                                    kickstart_version=rom_version,
                                    options=config.os_cd_options)
    if amigacd.FAMIOS.key in match.release.chosen(config.os_cd_options) \
            and not config.famios_licence_accepted:
        problems.append("FamiOS needs its licence accepted.")
    if problems:
        raise RuntimeError(" ".join(problems))

    #  Which release it was, for what is decided by it later on.
    config = dataclasses.replace(config, os_cd_release=match.release.key)
    progress.step(f"Installing {match.release.label} from "
                  f"{Path(config.os_cd).name}")
    staged = workdir / "amigaos"
    files = amigacd.stage(
        match, staged, progress, machine=machine,
        kickstart_version=rom_version,
        #  Emu68 is the processor on a PiStorm, and brings what it needs.
        real_cpu=(None if accelerator is machines.Accelerator.PISTORM
                  else machine.cpu_fitted(accelerator, card_cpu)),
        options=config.os_cd_options)
    progress.log(f"{files} files staged from the CD")

    _apply_boingbags(config, match.release, staged, machine, accelerator,
                     card_cpu, progress)
    if amigacd.FAMIOS.key in match.release.chosen(config.os_cd_options):
        config = _install_famios(config, staged, machine, accelerator,
                                 card_cpu, workdir, progress)

    #  A drive for a PiStorm on the Amiga's own IDE port: the board's own
    #  Kickstart can start it before Emu68 has taken over, so it waits for
    #  the one Emu68 loads - the boot card's, or else the disc's own.
    emu68_version = _drive_kickstart(config, workdir)
    if emu68_version:
        wait_for_emu68(staged, emu68_version, progress)

    #  The staged tree becomes the bootable partition's content.  A partition
    #  that already has content keeps it: somebody who pointed a drive at an
    #  image and *also* chose a CD meant both, and the CD is the base.
    partitions = []
    placed = False
    for spec in config.amiga_partitions:
        if not placed and spec.bootable and not spec.content_folder \
                and not spec.content_hdf:
            partitions.append(dataclasses.replace(spec,
                                                  content_folder=str(staged)))
            placed = True
        else:
            partitions.append(spec)
    if not placed:
        raise RuntimeError(
            "There is no empty bootable partition for the CD install to go on.")
    return dataclasses.replace(config, amiga_partitions=partitions,
                               system_source="cd")


#  Put at the top of the Startup-Sequence of a drive on the Amiga's own IDE
#  port, built for a PiStorm. ``{version}`` is the Kickstart Emu68 loads.
WAIT_FOR_EMU68 = """\
; Added by the PiStorm imager. This drive is on the Amiga's own IDE port, so
; the Amiga's own Kickstart can start it in the seconds before Emu68 has taken
; the machine over - and the system on it needs the Kickstart Emu68 loads.
; Emu68 restarts the machine into that one once it is running, so wait for it.
; One Wait, not a counted loop: T:, which counting needs, is not assigned yet.
Version >NIL: exec.library {version}
If Warn
  Echo "This is the Amiga's own Kickstart: waiting for the PiStorm to start."
  Wait {seconds}
  Echo "The PiStorm has not taken over, so the boot carries on as it is."
EndIf

"""
#  How long a drive waits for Emu68 before booting on regardless: long enough
#  for the Pi to start, short enough that a machine without one still boots.
EMU68_WAIT_SECONDS = 60


def wait_for_emu68(staged: Path, version: int,
                   progress: Progress | None = None) -> bool:
    """Make a staged system wait for Emu68 when the Amiga's own ROM starts it.

    On an A1200 the board's own 68EC020 runs the Kickstart soldered to it
    while the Pi is still starting Emu68, and Emu68 then restarts the
    machine into the Kickstart it loads. Nothing on the Pi's own card can be
    seen in those seconds, but a drive on the IDE port can, so it was booted
    there: a 3.2 system on a 3.1 ROM, which stopped the machine with a
    software failure before Emu68 ever took over.
    """
    sequence = staged / "S" / "Startup-Sequence"
    try:
        text = sequence.read_bytes().decode("latin-1")
    except OSError:
        return False
    if "waiting for the PiStorm" in text:
        return True
    lines = text.splitlines(keepends=True)
    #  After the script's own heading comments, before anything it runs.
    at = next((i for i, line in enumerate(lines)
               if line.strip() and not line.lstrip().startswith(";")),
              len(lines))
    block = WAIT_FOR_EMU68.format(version=version,
                                  seconds=EMU68_WAIT_SECONDS)
    sequence.write_bytes("".join(lines[:at] + [block] + lines[at:])
                         .encode("latin-1"))
    if progress is not None:
        progress.log(f"S:Startup-Sequence waits for Emu68 if the Amiga's own "
                     f"Kickstart, older than V{version}, starts this drive")
    return True


FAMIOS_DRAWER = "FamiOS"


def _install_famios(config: BuildConfig, staged: Path,
                    machine: machines.Machine,
                    accelerator: machines.Accelerator, card_cpu,
                    workdir: Path, progress: Progress) -> BuildConfig:
    """Fetch FamiOS and lay it on the staged system, as its installer would.

    When installers are not to run now, its complete installer is staged
    instead. Its S:User-Startup blocks come back in the config, to be written with the
    packages' lines.
    """
    from . import famios, packages                            # noqa: PLC0415

    progress.step("Installing FamiOS")
    installer = famios.prepare(progress, workdir / "famios")
    if config.installers != firstboot.NOW:
        drawer = f"{packages.STAGING}/{FAMIOS_DRAWER}"
        famios.stage_installer(installer, staged, drawer, progress)
        return dataclasses.replace(config, famios_build=installer.label,
                                   famios_staged=drawer)
    cpu = machine.cpu_fitted(accelerator, card_cpu)
    #  The catalogue's AmiSSL lands in SYS:AmiSSL when the packages are laid
    #  on, with its own assign; FamiOS's libraries go in the same drawer and
    #  only where they are newer.
    amissl = any(
        line.lower().startswith("assign amissl:")
        for key in packages.expand(config.package_keys)
        if (package := packages.CATALOGUE_BY_KEY.get(key))
        for line in package.startup)
    result = famios.install(
        installer, staged, cpu, amissl_present=amissl,
        amissl_at=(staged / packages.AMISSL, f"SYS:{packages.AMISSL}")
        if amissl else None,
        progress=progress)
    lines = [line for name, body in result.blocks
             for line in famios.format_block(name, body)]
    progress.log(f"  FamiOS: {result.files} files installed")
    return dataclasses.replace(config, famios_startup=lines,
                               famios_build=installer.label)


def _apply_boingbags(config: BuildConfig, release, staged: Path,
                     machine: machines.Machine,
                     accelerator: machines.Accelerator,
                     card_cpu, progress: Progress) -> None:
    """Lay the update packs over the staged system, oldest first."""
    from . import bbupdate, boingbag, packages                # noqa: PLC0415

    if not config.boingbag_archives:
        return
    wanted = set(config.boingbags)
    cpu = machine.cpu_fitted(accelerator, card_cpu)
    #  Emu68 has an FPU unless the card is booted with its "nofpu" switch,
    #  which this imager does not write - so the builds that want one are the
    #  right ones to install.
    has_fpu = True

    unpacked: list[Path] = []
    for archive in config.boingbag_archives:
        where = packages.unpack(Path(archive), progress)
        if where is None:
            progress.log(f"WARNING: {Path(archive).name} could not be unpacked, "
                         f"so its updates are not on this card")
            continue
        unpacked.append(where)

    for bag in boingbag.for_release(release.key):
        if wanted and bag.key not in wanted:
            continue
        if not wanted and not bag.default_on:
            continue
        root = next((found for found in
                     (boingbag.find_root(where, bag) for where in unpacked)
                     if found is not None), None)
        if root is None:
            continue
        progress.step(f"Applying {bag.label}")
        written = boingbag.stage(bag, root, staged, machine, cpu, has_fpu,
                                 progress)
        progress.log(f"  {written} files from {bag.label}")
        if boingbag.is_locked(root, bag):
            bbupdate.apply_or_report(
                bag, root, staged, machine, config.kickstart_path, progress,
                use_emulator=config.boingbag_emulator,
                #  The disc itself: its Updater checks for the CD it is an
                #  update for before it will apply anything, so a run without
                #  it sits at "Please insert volume AmigaOS3.9" until it
                #  times out.
                disc_image=config.os_cd,
                #  The trapdoor choice is recorded as this cmdline switch, and
                #  it decides how much chip RAM the finished machine has - so
                #  the emulator running the update is given the same.
                trapdoor_to_chip=("move_slow_to_chip"
                                  in config.boot_options.extra_cmdline))


def _run_copy(config: BuildConfig, progress: Progress) -> None:
    """A backup or a restore, held to the same rules as any other job."""
    from . import backup                                    # noqa: PLC0415
    problems = config.validate()
    if problems:
        raise RuntimeError("; ".join(problems))
    if config.mode is BuildMode.BACKUP:
        backup.backup(config.target, config.backup_file,
                      fmt=config.backup_format,
                      used_only=config.backup_used_only,
                      is_device=config.target_is_device, progress=progress)
        return
    backup.restore(config.source_image, config.target,
                   is_device=config.target_is_device,
                   skip_checksum=config.restore_skip_checksum,
                   confirmed=config.restore_confirmed,
                   verify_write=config.verify_write, progress=progress)


def run_build(config: BuildConfig, progress: Progress) -> None:
    """Build the card, saying plainly when the card itself is what failed."""
    try:
        _run_build(config, progress)
    except OSError as error:
        #  A card that leaves the bus mid-build fails every request from then
        #  on, and the bare "Input/output error" that reached the log said
        #  nothing about whose fault it was. It is worth naming, because the
        #  answer is never "build the image again".
        if config.target_is_device and error.errno in devices.GONE_AWAY:
            raise RuntimeError(devices.CARD_STOPPED_ANSWERING.format(
                path=config.target,
                reason=os.strerror(error.errno))) from error
        raise


#  The build's own scratch folder while one runs, so what is made on the
#  way - the user's decrypted Kickstarts among it - goes when the build does,
#  rather than staying in /tmp, owned by root after a write under pkexec.
_BUILD_SCRATCH: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "build_scratch", default=None)


def _scratch(prefix: str) -> Path:
    """A fresh folder for something the build makes, inside its own."""
    return Path(tempfile.mkdtemp(prefix=prefix, dir=_BUILD_SCRATCH.get()))


def _run_amipi603(config: BuildConfig, progress: Progress) -> None:
    """A card made by AmiPi603's own card maker, then written as it is.

    The imager's Emu68, AmigaOS 3.x layout and packages play no part: the
    card maker makes the whole card, from the release fetched into the cache
    and the user's own disc and Kickstart. Its image goes to the card, or is
    kept as the output file.
    """
    if config.cache_root:
        emu68.use_cache(config.cache_root)
    for concern in config.concerns():
        progress.log(f"NOTE: {concern}")
    problems = config.validate()
    if problems:
        raise RuntimeError("; ".join(problems))
    card = None
    if config.target_is_device:
        devices.claim_for_writing(config.target, progress.log)
        card = devices.device_size(config.target)
    options = amipi603.options_of(config, card)
    progress.step("Fetching AmiPi603")
    tools = amipi603.prepare_tools(config.amipi603_tag, config.amipi603_video,
                                   progress)
    work = Path(tempfile.mkdtemp(prefix="work-", dir=amipi603.cache_root()))
    try:
        need = amipi603.image_size(options.system_mb, options.work_mb)
        free = shutil.disk_usage(work).free
        if free < need:
            raise RuntimeError(
                f"The card image needs {human_size(need)} in the download "
                f"cache folder and only {human_size(free)} is free there.")
        image = amipi603.make_image(tools, options, work, progress)
        _hand_over_image(config, image, progress)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    progress.step("Done")
    for line in amipi603.summary(tools, options):
        progress.log(line)
    progress.fraction(1.0)


NOT_READ_BACK = ("The card was not read back to check it: the check is "
                 "switched off.")


def _verify_then_reread(config: BuildConfig, reference, progress: Progress,
                        reader=None) -> None:
    """Read the card back; if that is cancelled, still refresh the kernel's
    view of the partitions the finished write left."""
    try:
        readback.verify(config.target, reference, progress, reader)
    except Cancelled:
        progress.log("Cancelled while checking the card: it was written but "
                     "not fully checked.")
        devices.reread_partition_table(config.target, progress.log)
        raise


def _finish_writes(config: BuildConfig, handle, progress: Progress) -> None:
    """Flush a build's writes to the device, then read them back.

    The reference comes from the handle's shadow copy of what was sent, never
    from the device, so a card that loses writes cannot vouch for itself.
    """
    handle.flush()
    tracked = isinstance(handle, readback.TrackedHandle)
    try:
        try:
            reference = (handle.reference(progress)
                         if tracked and handle.shadowed else None)
        except Cancelled:
            os.fsync(handle.fileno())
            progress.log("Cancelled before the card was checked: it was "
                         "written but not read back.")
            devices.reread_partition_table(config.target, progress.log)
            raise
        os.fsync(handle.fileno())
        if reference is not None:
            subprocess.run(["sync"], check=False)
            _verify_then_reread(config, reference, progress,
                                handle.shadow_reader)
        elif tracked:
            progress.log(f"The card was not read back to check it: the "
                         f"copy of what was written could not be kept "
                         f"({handle.shadow_error}).")
        elif config.target_is_device:
            progress.log(NOT_READ_BACK)
    finally:
        if tracked:
            handle.discard()


def _hand_over_image(config: BuildConfig, image: Path,
                     progress: Progress) -> None:
    """Write a finished card image to the card, or keep it as the file."""
    size = image.stat().st_size
    if config.target_is_device:
        card = devices.device_size(config.target)
        if size > card:
            raise RuntimeError(f"The image is {human_size(size)} and the "
                               f"card holds {human_size(card)}.")
    progress.step(f"Writing the image to {config.target}")
    if not config.target_is_device:
        Path(config.target).parent.mkdir(parents=True, exist_ok=True)
        handle = open(config.target, "wb")
    else:
        handle = _open_target(config)
    check = config.target_is_device and config.verify_write
    with handle, open(image, "rb") as source:
        if check:
            reference = readback.copy_and_hash(source, handle, size, progress)
        else:
            copy_stream(source, handle, size, progress)
        handle.flush()
        os.fsync(handle.fileno())
    if config.target_is_device:
        subprocess.run(["sync"], check=False)
        if check:
            with open(image, "rb") as source:
                def written(offset: int, length: int) -> bytes:
                    source.seek(offset)
                    return source.read(length)
                _verify_then_reread(config, reference, progress, written)
        else:
            progress.log(NOT_READ_BACK)
        devices.reread_partition_table(config.target, progress.log)


def _run_build(config: BuildConfig, progress: Progress,
               checked: bool = False) -> None:
    if config.drives_target:
        #  Said and checked once, for the build as a whole: the halves on
        #  their own each thought the other was not being written, and the
        #  drives half logged that the boot card had to be built separately.
        for concern in config.concerns():
            progress.log(f"NOTE: {concern}")
        problems = config.validate()
        if problems:
            raise RuntimeError("; ".join(problems))
        #  The drives half is the one that needs the handler, and it runs
        #  second: fetch it first so a failure leaves the boot card untouched.
        ensure_pfs3_handler(config, progress)
        progress.step(f"The boot card: {config.target}")
        progress.log(f"Writing the Pi's boot card to {config.target}, then "
                     f"the Amiga drives to {config.drives_target}")
        _run_build(config.boot_card_part(), progress, checked=True)
        progress.step(f"The Amiga drives: {config.drives_target}")
        _run_build(config.drives_part(), progress, checked=True)
        return
    if config.mode in COPY_MODES:
        _run_copy(config, progress)
        return
    if config.mode is BuildMode.AMIPI603:
        _run_amipi603(config, progress)
        return
    if config.mode is BuildMode.SOFTWARE:
        _run_software(config, progress)
        return
    if config.mode is BuildMode.EXPORT:
        from . import export as export_module                # noqa: PLC0415
        written = export_module.export(config.source_image, config.export_drives,
                                       config.export_dir, progress)
        progress.step("Done")
        progress.log(f"{len(written)} drive(s) exported to {config.export_dir}")
        return
    if config.cache_root:
        emu68.use_cache(config.cache_root)
    if not checked:
        for concern in config.concerns():
            #  Said before anything is written, and the build goes ahead:
            #  these are choices that work and probably were not meant.
            progress.log(f"NOTE: {concern}")
        problems = config.validate()
        if problems:
            raise RuntimeError("; ".join(problems))

    _check_emu68_before_writing(config)
    ensure_pfs3_handler(config, progress)

    if config.target_is_device:
        devices.claim_for_writing(config.target, progress.log)

    target_size = _target_size(config)
    progress.log(f"Target {config.target} - {human_size(target_size)}")

    shadowed = None
    workdir = Path(tempfile.mkdtemp(prefix="pistorm-imager-"))
    scratch = _BUILD_SCRATCH.set(workdir)
    software = _BUILD_SOFTWARE.set({})
    try:
        emu68_files: list[Path] = []
        emu68_root: Path | None = None
        #  Rebuilding one Amiga drive writes nothing to the boot partition,
        #  so there is no Emu68 to fetch.
        if config.install_emu68 and config.mode is not BuildMode.REWRITE:
            emu68_files, emu68_root = _prepare_emu68(config, workdir, progress)
        #  A CD install becomes an ordinary folder of content, so everything
        #  that already happens to a filled drive - the compatibility pass, the
        #  startup editing, the icons, the packages laid on top - happens to it
        #  too, rather than needing a second version of all of that.
        if config.os_cd:
            config = _prepare_os_cd(config, workdir, progress)
        config = _bring_ide_driver(config, workdir, progress, target_size)

        create_size = target_size if (config.mode in (BuildMode.FRESH, BuildMode.HDF)
                                      and not config.target_is_device) else None
        with _open_target(config, create_size) as handle:
            if config.target_is_device and config.verify_write:
                handle = shadowed = readback.TrackedHandle(
                    handle, emu68.cache_dir())
            if config.output_hdf:
                _build_hdf_output(config, handle, target_size, progress)
                _finish_writes(config, handle, progress)
                progress.fraction(1.0)
                progress.step("Done")
                return

            if config.mode is BuildMode.IMAGE:
                _write_image(config, handle, target_size, progress)

            if config.mode is BuildMode.REWRITE:
                _rewrite_drive(config, handle, target_size, progress)
            elif config.mode in (BuildMode.FRESH, BuildMode.HDF):
                boot_part, amiga_part = _write_partition_table(
                    handle, config, target_size, progress)
                #  An Amiga-drives-only card has no boot partition to make or
                #  copy, so the whole FAT32 pass is skipped rather than made
                #  to cope with a partition that is not there.

                if boot_part is not None:
                    progress.step("Creating the FAT32 boot partition")
                    boot_image = _make_boot_filesystem(boot_part.size_bytes,
                                                       workdir, progress)
                    with open(boot_image, "r+b") as boot_handle:
                        fs = Fat32(boot_handle)
                        _populate_boot(fs, config, emu68_files, emu68_root,
                                       progress)
                        boot_handle.flush()
                        os.fsync(boot_handle.fileno())
                    progress.step("Copying the boot partition onto the card")
                    with open(boot_image, "rb") as boot_handle:
                        handle.seek(boot_part.start_bytes)
                        copy_stream(boot_handle, handle, boot_part.size_bytes,
                                    progress)

                if amiga_part is None:
                    #  Boot-only: there is no Amiga drive on this card, so
                    #  there is no RDB to write, nothing to install AmigaOS
                    #  onto and no content to copy. The card is finished.
                    progress.log("The Amiga side is left to your own storage: "
                                 "this card carries Emu68 and the Kickstart "
                                 "and claims no space beyond the boot "
                                 "partition.")
                elif config.mode is BuildMode.HDF:
                    _write_hdf(config, handle, amiga_part, progress)
                    check_and_repair(handle, amiga_part.start_bytes,
                                     amiga_part.size_bytes, config, progress)
                else:
                    progress.step("Writing the Amiga partition table (RDB)")
                    table = _build_rdb(config, amiga_part.sector_count, progress)
                    table.write(handle, amiga_part.start_bytes)
                    for line in table.describe().splitlines():
                        progress.log(line)
                    if config.install_amigaos \
                            and not _boot_drive_is_filled(config):
                        _install_amigaos(config, handle, amiga_part, table, progress)
                    if any(_fills(p) for p in config.amiga_partitions):
                        _check_the_system_can_boot(config, progress)
                        _install_content(config, handle, amiga_part, table, progress)
                    _format_empty_partitions(config, handle, amiga_part, table,
                                             progress)
                    #  A drive imported onto a card built here carries a saved
                    #  screen mode exactly as a whole prepared image does, and
                    #  this ran only for those - so a card whose DH0 came from
                    #  an .hdf opened Workbench on a screen it has not got.
                    if config.patch_display \
                            and config.brings_a_system_from_elsewhere():
                        progress.step("Adapting the display setup on the card")
                        postwrite.adapt_display(handle, amiga_part.start_bytes,
                                                table, config.rtg_display,
                                                progress)
            else:
                parts = mbr.read_table(handle)
                boot_part = _find_boot_partition(parts)
                progress.log(f"Boot partition: {boot_part}")
                fs = Fat32(handle, boot_part.start_bytes)
                _populate_boot(fs, config, emu68_files, emu68_root, progress)
                #  Updating the boot partition (CUSTOMISE) leaves the Amiga
                #  drives alone: no repair of the table, no display
                #  adaptation, and no partition added in the space left over.
                amiga_part = _find_amiga_partition(parts)
                if amiga_part is not None \
                        and config.mode is not BuildMode.CUSTOMISE:
                    check_and_repair(handle, amiga_part.start_bytes,
                                     amiga_part.size_bytes, config, progress)

            if config.expand_to_fill and config.mode not in (
                    BuildMode.REWRITE, BuildMode.CUSTOMISE):
                _expand(handle, config, target_size, progress)

            _finish_writes(config, handle, progress)

        progress.step("Flushing to disk")
        if config.target_is_device:
            subprocess.run(["sync"], check=False)
            devices.reread_partition_table(config.target, progress.log)
        progress.fraction(1.0)
        progress.step("Done")
    finally:
        if shadowed is not None:
            shadowed.discard()
        _BUILD_SCRATCH.reset(scratch)
        _BUILD_SOFTWARE.reset(software)
        shutil.rmtree(workdir, ignore_errors=True)
