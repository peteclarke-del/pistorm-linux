"""What a build would write, worked out without writing it.

``build_plan`` reads a :class:`~.builder.BuildConfig` and the catalogue and
describes the card: the partitions, the boot configuration, the packages with
the files they place on each drive, and the first-boot queue. It opens no
device, unmounts nothing and downloads nothing; a software change is the one
plan that reads the card, read-only, to see what is on it. What only an archive can say,
such as the files inside it, is listed under ``unknown`` instead of fetched.
"""
from __future__ import annotations

import dataclasses
import zipfile
from pathlib import Path

from . import (amipi603, bootcfg, builder, emu68, firstboot, imgsrc, mbr, rdb,
               packages)
from .util import MIB, align_up, human_size

#  Said wherever a setting depends on the Emu68 release, which a dry run does
#  not fetch.
RELEASE_UNREAD = ("The Emu68 release is not downloaded, so its own config.txt "
                  "lines, the device tree overlays it ships and the files in "
                  "it are not shown; only the settings this build adds are.")


@dataclasses.dataclass
class PlannedPartition:
    """One partition, in the table it belongs to."""
    table: str                 # "MBR" or "RDB"
    name: str
    size: int | None           # bytes; None where it is only known on the card
    filesystem: str
    note: str = ""


@dataclasses.dataclass
class PlannedFile:
    """A file or drawer, and where it comes from."""
    path: str
    source: str
    note: str = ""


@dataclasses.dataclass
class PlannedPackage:
    key: str
    label: str
    version: str
    why: str                   # "chosen", or what needs it
    drive: str
    #  "Question: answer" for each choice the package asks.
    choices: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Plan:
    mode: builder.BuildMode
    task: str
    target: str
    target_size: int | None = None
    notes: list[str] = dataclasses.field(default_factory=list)
    partitions: list[PlannedPartition] = dataclasses.field(default_factory=list)
    boot_files: list[PlannedFile] = dataclasses.field(default_factory=list)
    config_txt: list[str] = dataclasses.field(default_factory=list)
    cmdline_txt: str = ""
    packages: list[PlannedPackage] = dataclasses.field(default_factory=list)
    changes: list[str] = dataclasses.field(default_factory=list)
    left_out: list[str] = dataclasses.field(default_factory=list)
    drives: dict[str, list[PlannedFile]] = dataclasses.field(
        default_factory=dict)
    first_boot: list[str] = dataclasses.field(default_factory=list)
    unknown: list[str] = dataclasses.field(default_factory=list)
    problems: list[str] = dataclasses.field(default_factory=list)
    concerns: list[str] = dataclasses.field(default_factory=list)
    #  The other half of a build that writes two targets.
    companion: "Plan | None" = None

    @property
    def ok(self) -> bool:
        return not self.problems

    def text(self) -> str:
        return render(self)


def _size(value: int | None) -> str:
    return human_size(value) if value is not None else "size read from the card"


def render(plan: Plan) -> str:
    """The plan as the plain text the command line and the window show."""
    out = [f"{plan.task}: {plan.target or '(no target chosen)'}"
           + (f" ({human_size(plan.target_size)})" if plan.target_size else "")]
    out += plan.notes
    if plan.partitions:
        out += ["", "Partitions"]
        for part in plan.partitions:
            line = f"  {part.table}  {part.name}  {_size(part.size)}  " \
                   f"{part.filesystem}"
            out.append(line + (f"  {part.note}" if part.note else ""))
    if plan.boot_files or plan.config_txt or plan.cmdline_txt:
        out += ["", "Boot partition"]
        for item in plan.boot_files:
            out.append(f"  {item.path}  {item.source}"
                       + (f"  {item.note}" if item.note else ""))
        if plan.config_txt:
            out.append("  config.txt sets:")
            out += [f"    {line}" for line in plan.config_txt]
        if plan.cmdline_txt:
            out.append(f"  cmdline.txt: {plan.cmdline_txt}")
    if plan.packages:
        out += ["", "Packages"]
        for item in plan.packages:
            out.append(f"  {item.label}  {item.version}  on {item.drive}"
                       + ("" if item.why == "chosen" else f"  ({item.why})"))
            out += [f"    {line}" for line in item.choices]
    if plan.changes:
        out += ["", "Software changes"] + [f"  {line}" for line in plan.changes]
    if plan.left_out:
        out += ["", "Chosen but left out"] + [f"  {line}"
                                              for line in plan.left_out]
    for drive, files in plan.drives.items():
        out += ["", f"Files on {drive}"]
        for item in files:
            out.append(f"  {item.path}  {item.source}"
                       + (f"  {item.note}" if item.note else ""))
    if plan.first_boot:
        out += ["", "First boot"] + [f"  {line}" for line in plan.first_boot]
    if plan.unknown:
        out += ["", "Known only after downloading"] + [
            f"  {line}" for line in plan.unknown]
    if plan.concerns:
        out += ["", "Worth checking"] + [f"  {line}"
                                          for line in plan.concerns]
    if plan.problems:
        out += ["", "Problems, which stop the build"] + [
            f"  {line}" for line in plan.problems]
    if plan.companion is not None:
        out += ["", "-" * 40, render(plan.companion)]
    return "\n".join(out)


def _target_size(config: builder.BuildConfig) -> int | None:
    """The size of the target, or None where it cannot be had without
    opening something that is not there."""
    if not config.target:
        return None
    try:
        return builder._target_size(config)
    except OSError:
        return None


def _mbr_rows(config: builder.BuildConfig, total: int | None,
              plan: Plan) -> list[PlannedPartition]:
    if config.amiga_only:
        plan.notes.append("No MBR: the Rigid Disk Block starts at block 0, "
                          "where an Amiga controller looks for it.")
        return []
    boot_size = align_up(config.boot_size, MIB)
    rows = [PlannedPartition("MBR", "1: boot", boot_size, "FAT32 (0x0C)",
                             "bootable")]
    if config.boot_only:
        rows[0].note += "; the rest of the card is left unclaimed"
        return rows
    left = None
    if total is not None:
        try:
            _boot, amiga = builder.partition_layout(config, total)
            left = amiga.size_bytes if amiga is not None else None
        except RuntimeError as error:
            plan.problems.append(str(error))
    rows.append(PlannedPartition("MBR", "2: Amiga", left, "Rigid Disk (0x76)"))
    return rows


def _rdb_rows(config: builder.BuildConfig, room: int | None,
              specs: list[builder.AmigaPartitionSpec],
              note: str = "") -> list[PlannedPartition]:
    """The drives an RDB would hold, with the sizes the layout gives them."""
    sizes: list[int | None] = [spec.size for spec in specs]
    if room is not None and specs:
        geometry = rdb.Geometry()
        try:
            laid = rdb.layout(
                geometry, room // 512,
                [(s.name, s.size, rdb.parse_dostype(s.dostype)) for s in specs],
                reserved_blocks=builder.RDB_RESERVED_BLOCKS)
            sizes = [part.size_bytes(geometry) for part in laid]
        except ValueError:
            pass
    rows = []
    for spec, size in zip(specs, sizes):
        label = spec.dostype
        extras = [x for x in (
            "boots" if spec.bootable else "", note,
            f"from {Path(spec.content_hdf).name}" if spec.content_hdf else "",
            f"from the folder {Path(spec.content_folder).name}"
            if spec.content_folder else "") if x]
        rows.append(PlannedPartition(
            "RDB", spec.name, size, label, "; ".join(extras)))
    return rows


def _image_rows(config: builder.BuildConfig, plan: Plan) -> None:
    """What an image will leave on the card, read from the file itself."""
    try:
        source = imgsrc.inspect(config.source_image)
    except (OSError, RuntimeError) as error:
        plan.notes.append(f"The image could not be read: {error}")
        return
    plan.notes.append(f"{source.path.name} is written to the card as it is"
                      + (f", {human_size(source.write_size)} once unpacked"
                         if source.write_size else ""))
    if source.compression != "none":
        plan.unknown.append("The partitions in a compressed image, which "
                            "are read when it is written.")
        return
    try:
        with open(source.path, "rb") as handle:
            found = mbr.read_table(handle)
    except (OSError, ValueError):
        plan.unknown.append("The image has no partition table this tool "
                            "reads, so its layout is not shown.")
        return
    for part in found:
        if not part.empty:
            plan.partitions.append(PlannedPartition(
                "MBR", f"{part.index + 1}", part.size_bytes, part.type_name,
                "from the image"))


def _hdf_rows(config: builder.BuildConfig, room: int | None,
              plan: Plan) -> None:
    try:
        info = builder.inspect_hdf(config.hdf_image)
    except (OSError, RuntimeError) as error:
        plan.notes.append(f"The Amiga drive image could not be read: {error}")
        return
    plan.notes.append(info.description)
    if info.table is None:
        plan.unknown.append("The partitions of the Amiga drive image, which "
                            "has no Rigid Disk Block.")
        return
    geometry = info.table.geometry
    for part in info.table.partitions:
        plan.partitions.append(PlannedPartition(
            "RDB", part.drive_name, part.size_bytes(geometry),
            rdb.dostype_name(part.dostype), "from the image"
            + ("; boots" if part.bootable else "")))
    if room is not None and (info.source_length or info.size) > room:
        plan.problems.append(
            f"The Amiga drive image needs "
            f"{human_size(info.source_length or info.size)} but the Amiga "
            f"partition is {human_size(room)}.")


def _copy_notes(config: builder.BuildConfig, plan: Plan) -> None:
    """What a backup or a restore does; neither changes any file's contents."""
    from . import backup                                    # noqa: PLC0415
    if config.mode is builder.BuildMode.BACKUP:
        what = ("up to the end of its last partition"
                if config.backup_used_only else "all of it")
        plan.notes.append(
            f"{config.target} is read, {what}, into {config.backup_file} "
            f"as {config.backup_format}, with a SHA-256 beside it. "
            f"Nothing on it is changed.")
        return
    name = Path(config.source_image).name
    try:
        needed = backup.inspect_backup(config.source_image).required
    except (OSError, RuntimeError):
        needed = None
    plan.notes.append(
        f"{name} is written to {config.target}"
        + (f", {human_size(needed)} of it" if needed else "")
        + ". Its checksum is checked first"
        + (" (waived)" if config.restore_skip_checksum else "")
        + ", and a target too small for it is refused.")
    if config.target_is_device:
        plan.notes.append(f"Everything on {config.target} is erased.")


def _partitions(config: builder.BuildConfig, total: int | None,
                plan: Plan) -> None:
    mode = config.mode
    if mode is builder.BuildMode.EXPORT:
        plan.notes.append(
            f"Drives {', '.join(config.export_drives) or '(none chosen)'} are "
            f"read out of {Path(config.source_image).name} as .hdf files into "
            f"{config.export_dir}. No card is written.")
        return
    if mode in builder.COPY_MODES:
        _copy_notes(config, plan)
        return
    if mode is builder.BuildMode.REWRITE:
        plan.notes.append(
            f"{config.rewrite_drive} is formatted and filled again; the "
            f"partition table, the boot partition and every other drive stay "
            f"as they are.")
        return
    if mode is builder.BuildMode.SOFTWARE:
        plan.notes.append(
            "Software is added and taken off one file at a time; nothing is "
            "formatted, and the partition table, the boot partition and "
            "every other drive stay as they are. A copy of what is overwritten "
            "is kept until the change is checked.")
        _software_changes(config, plan)
        return
    if mode is builder.BuildMode.CUSTOMISE:
        plan.notes.append("The partition table and the Amiga drives stay as "
                          "they are; the boot partition is updated.")
        return
    if mode is builder.BuildMode.IMAGE:
        _image_rows(config, plan)
        if config.expand_to_fill and config.extra_partitions:
            plan.partitions += _rdb_rows(
                config, None, config.extra_partitions,
                "made in the space the image leaves")
        return
    if config.output_hdf:
        plan.notes.append("The Amiga drives are written as an .hdf file; "
                          "there is no boot partition.")
        plan.partitions += _rdb_rows(config, total, config.amiga_partitions)
        return
    plan.partitions += _mbr_rows(config, total, plan)
    room = plan.partitions[-1].size if plan.partitions and \
        plan.partitions[-1].name == "2: Amiga" else (
        total if config.amiga_only else None)
    if config.boot_only:
        return
    if mode is builder.BuildMode.HDF:
        _hdf_rows(config, room, plan)
    else:
        plan.partitions += _rdb_rows(config, room, config.amiga_partitions)


def _software_changes(config: builder.BuildConfig, plan: Plan) -> None:
    """What a software change would do, from reading the card."""
    if not config.target or (not config.target_is_device
                             and not Path(config.target).is_file()):
        return
    try:
        card = builder.inspect_software_card(config)
    except OSError as error:
        plan.problems.append(f"The card cannot be read: {error}")
        return
    if card.drive:
        plan.notes.append(f"Drive {card.drive}, {card.filesystem}.")
    shown = ", ".join(p.label or p.key for p in card.record.packages.values())
    plan.changes.append("On the card now: "
                        + (shown or "nothing the imager can remove") + ".")
    changes = builder.software_plan(config, card)
    for problem in changes.problems:
        if problem not in plan.problems:
            plan.problems.append(problem)
    plan.notes += changes.notes
    for key in changes.removes:
        package = card.record.packages[key]
        lines = [f"{len(package.files)} file(s) removed if they are as the "
                 f"imager wrote them; any you changed are kept"]
        if package.startup:
            lines.append(f"{len(package.startup)} line(s) taken out of "
                         f"S:User-Startup")
        plan.changes.append(f"Take off {package.label or key}: "
                            + "; ".join(lines) + ".")
    for key in changes.adds + changes.also:
        label = packages.CATALOGUE_BY_KEY[key].label
        extra = "" if key in changes.adds else " (needed by what you added)"
        plan.changes.append(f"Put on {label}{extra}.")
        plan.unknown.append(f"{label}: files and size, once downloaded")
    if changes.empty and not changes.problems:
        plan.changes.append("Nothing to change.")


def _release_overlays(config: builder.BuildConfig) -> frozenset[str] | None:
    """The overlays of a release that is already on this computer, or None.

    A prepared folder or a local archive can be listed without fetching or
    unpacking anything; a release that has to be downloaded cannot.
    """
    if config.emu68_prepared_dir:
        root = Path(config.emu68_prepared_dir)
        if root.is_dir():
            return emu68.overlays_in(p for p in root.rglob("*") if p.is_file())
    if config.emu68_archive and zipfile.is_zipfile(config.emu68_archive):
        with zipfile.ZipFile(config.emu68_archive) as archive:
            return emu68.overlays_in(archive.namelist())
    return None


def _boot(config: builder.BuildConfig, plan: Plan) -> None:
    """The files, config.txt and cmdline.txt the boot partition gets."""
    options = dataclasses.replace(config.boot_options)
    if config.needs_writable_boot() and not options.sd_unit0_rw:
        options.sd_unit0_rw = True
    if config.install_emu68:
        release = config.release_tag or "the newest stable release"
        variant = emu68.VARIANTS_BY_KEY.get(config.variant)
        plan.boot_files.append(PlannedFile(
            "Emu68", f"{release} for "
            f"{variant.label if variant else config.variant}",
            "kernel, firmware and device trees"))
        if config.emu68_archive:
            plan.boot_files[-1].source = (
                f"{Path(config.emu68_archive).name} on this computer")
    else:
        plan.notes.append("The Emu68 already on the card is kept.")
    if config.kickstart_path:
        plan.boot_files.append(PlannedFile(
            config.kickstart_name, Path(config.kickstart_path).name,
            "Kickstart ROM"))
        options.kickstart_file = config.kickstart_name
    if config.wifi_ssid:
        plan.boot_files.append(PlannedFile(
            "wpa_supplicant.conf", f"network {config.wifi_ssid!r}",
            "the password is not shown"))
    for extra in config.extra_boot_files:
        plan.boot_files.append(PlannedFile(Path(extra).name, extra))
    for addon in config.chosen_addons():
        plan.boot_files.append(PlannedFile(addon.label, "add-on",
                                           "put on the boot partition"))

    overlays = _release_overlays(config)
    known = overlays is not None
    overlays = overlays or frozenset()
    sd_overlay = bootcfg.sd_overlay_for(config.pi_model)
    template = bootcfg.ConfigTxt("")
    options.apply_config(template, overlays=overlays, sd_overlay=sd_overlay,
                         pi_model=config.pi().value)
    for setting, smallest in config.config_minimums().items():
        template.set(setting, str(smallest))
    plan.config_txt = [line for line in template.text().splitlines()
                       if line.strip() and not line.lstrip().startswith("#")]
    plan.cmdline_txt = options.cmdline(overlays=overlays,
                                       sd_overlay=sd_overlay)
    if not known:
        plan.unknown.append(RELEASE_UNREAD)


def _system(config: builder.BuildConfig, plan: Plan) -> None:
    """What puts an operating system and its content on the drives."""
    boot = _boot_drive(config)
    for spec in config.amiga_partitions:
        drive = spec.name + ":"
        if spec.content_hdf:
            plan.drives.setdefault(drive, []).append(PlannedFile(
                "(everything)", Path(spec.content_hdf).name,
                "files read out of the drive image"
                + (f", partition {spec.content_hdf_partition}"
                   if spec.content_hdf_partition else "")))
        if spec.content_folder:
            plan.drives.setdefault(drive, []).append(PlannedFile(
                "(everything)", spec.content_folder, "copied from the folder"))
    if config.install_amigaos and not any(
            spec.bootable and (spec.content_hdf or spec.content_folder)
            for spec in config.amiga_partitions):
        if config.os_cd:
            origin, how = Path(config.os_cd).name, "installed from the disc"
        else:
            origin = config.adf_folder or "(no folder chosen)"
            how = ("installed from the floppy images"
                   + (f", release {config.adf_version}"
                      if config.adf_version else ""))
        plan.drives.setdefault(boot + ":", []).insert(0, PlannedFile(
            "AmigaOS", origin, how))
        plan.unknown.append("The files AmigaOS installs, which the disc or "
                            "the disks decide.")


def _version(download: packages.Download | None) -> str:
    """What the catalogue says about the release of a package, without asking
    its publisher: the name of the archive, or how the newest is picked."""
    if download is None:
        return "no download"
    if download.asset:
        return "newest build matching " + download.asset
    if download.manual:
        return "from a copy in the cache, " + (download.filename or "by hand")
    return download.filename


def _boot_drive(config: builder.BuildConfig) -> str:
    for spec in config.amiga_partitions:
        if spec.bootable:
            return spec.name
    return config.amiga_partitions[0].name if config.amiga_partitions else "SYS"


def _package_files(config: builder.BuildConfig, package: packages.Package,
                   chosen: list[str], settings: dict[str, str]
                   ) -> tuple[list[tuple[str, PlannedFile]], list[str]]:
    """The files one package places, each with the destination it lands in,
    and what is only known from inside the archive."""
    if config.installers != firstboot.NOW:
        package = packages.for_own_installer(package)
    download = package.archive(config.cpu(), config.driver_flavour())
    if download is None:
        return [], []
    source = download.filename or download.path
    out: list[tuple[str, PlannedFile]] = []
    unknown: list[str] = []

    def put(destination: str, name: str, origin: str, note: str = "") -> None:
        out.append((destination, PlannedFile(
            f"{destination.strip('/')}/{name}".strip("/"), origin, note)))

    if download.merge:
        put("", "(by drawer)", source,
            "the archive's own drawers go to the card's")
        unknown.append(f"{package.label}: the files inside {source}.")
    elif not download.places_files:
        put(download.stage, "(whole archive)", source,
            "unpacked as it is")
        unknown.append(f"{package.label}: the files inside {source}.")
    placed = list(download.items)
    placed += [(inside, destination)
               for inside, destination, models in download.pi_items
               if config.pi() in models]
    placed += [(inside, destination)
               for inside, destination, needs in download.with_items
               if needs in chosen]
    for inside, destination in placed:
        put(destination, Path(inside).name, f"{source}: {inside}")
    for inside, destination, name in download.rename:
        put(destination, name, f"{source}: {inside}")
    for _inside, destination, name, _tool in download.retool:
        put(destination, name, source, "icon set to open its file")
    for _inside, destination, name, _types in download.tooltypes:
        put(destination, name, source, "icon with tool types set")
    picks = packages.picks_for(
        package, (config.package_choices or {}).get(package.key))
    for icon in download.icons:
        if packages.rule_holds(icon.choice, picks):
            put(icon.destination, icon.name, source,
                "icon with tool types set")
    for made in download.made:
        put(made.destination, made.name, f"{source}: {made.inside}",
            "made for this card")
    for item in download.write:
        if not item.wanted(chosen, picks):
            continue
        if item.when and not settings.get(item.when):
            continue
        text = packages.PLACEHOLDER.sub(
            lambda found: settings.get(found.group(1), found.group(0)),
            item.text)
        if packages.PLACEHOLDER.search(text):
            continue
        put(item.destination, item.name, "written by this tool")
    return out, unknown


def _answers(config: builder.BuildConfig,
             package: packages.Package) -> list[str]:
    """What each question of a package is answered, as the person reads it.

    Empty when the package's own installer asks them instead.
    """
    if config.installers != firstboot.NOW and package.staged:
        return []
    picks = packages.picks_for(
        package, (config.package_choices or {}).get(package.key))
    return [f"{choice.label}: "
            + next(o.label for o in choice.options
                   if o.value == picks[choice.key])
            for choice in package.choices]


def _software(config: builder.BuildConfig, plan: Plan) -> None:
    """The packages that reach the card and the files each puts on a drive."""
    asked = packages.expand(config.package_keys or [], config.os_release())
    keys = config.installed_package_keys()
    plan.left_out = [packages.CATALOGUE_BY_KEY[k].label for k in asked
                     if k not in keys and k in packages.CATALOGUE_BY_KEY]
    if not keys:
        return
    settings = {**packages.hardware_settings(config.pi()),
                **config.network_settings()}
    homes = builder.software_homes(config)
    boot = _boot_drive(config)
    named = set(config.package_keys or [])
    found: dict[str, list[tuple[str, PlannedFile]]] = {}
    credit: dict[tuple[str, str], str] = {}
    for key in keys:
        files, unknown = _package_files(
            config, packages.CATALOGUE_BY_KEY[key], keys, settings)
        found[key] = files
        plan.unknown += unknown
        for destination, entry in files:
            credit[(f"{key}/{entry.path}", destination)] = key
    #  The same rule the build applies when it keeps a kind of software on
    #  another drive.
    home_of = builder._homes_by_package(list(credit), credit, homes)
    for key in keys:
        package = packages.CATALOGUE_BY_KEY[key]
        needed_by = [packages.CATALOGUE_BY_KEY[o].label for o in keys
                     if o != key and key in packages.expand([o])]
        why = "chosen" if key in named else "needed by " + ", ".join(
            needed_by or ["another package"])
        home = home_of.get(key)
        plan.packages.append(PlannedPackage(
            key, package.label,
            _version(package.archive(config.cpu(), config.driver_flavour())),
            why, home or boot, _answers(config, package)))
        for destination, entry in found[key]:
            away = home and not packages.in_amigaos(destination)
            plan.drives.setdefault((home if away else boot) + ":",
                                   []).append(entry)
        if package.content_menu or package.kickstart_drawer \
                or package.per_content_drive:
            plan.unknown.append(f"{package.label}: the games and ROMs it "
                                f"lists, which depend on the content chosen.")
    lines = sum(len(packages.CATALOGUE_BY_KEY[k].startup) for k in keys)
    if lines:
        plan.drives.setdefault(boot + ":", []).append(PlannedFile(
            "S/User-Startup", "packages", f"{lines} startup line(s) added"))
    plan.drives.setdefault(boot + ":", []).append(PlannedFile(
        builder.MANIFEST_PATH, "this tool", "lists what the build added"))


def _first_boot(config: builder.BuildConfig, plan: Plan) -> None:
    """The installers that run on the Amiga's first boot, in order."""
    if not config.package_keys:
        return
    keys = config.installed_package_keys()
    by_hand = {p.key for p in packages.CATALOGUE if p.run_by_hand}
    queue = []
    for key in keys:
        package = packages.CATALOGUE_BY_KEY[key]
        if config.installers != firstboot.NOW:
            package = packages.for_own_installer(package)
        if key not in by_hand and packages.installs_itself(package):
            queue.append(package.label)
    if not queue:
        return
    if not firstboot.runs_installers(config.installers):
        plan.first_boot.append("Left in Storage/Install, to run by hand: "
                               + ", ".join(queue))
        return
    present = packages.INSTALLER_KEY in keys or packages.CATALOGUE_BY_KEY[
        packages.INSTALLER_KEY].provided_by(config.os_release())
    if not present:
        plan.first_boot.append(
            "Left in Storage/Install, to run by hand, because Commodore's "
            "Installer is neither selected nor part of this AmigaOS: "
            + ", ".join(queue))
        return
    plan.first_boot += [f"{n}. {label}" for n, label in enumerate(queue, 1)]
    plan.first_boot.append("Each runs from the FirstBoot project in WBStartup, "
                           "which removes itself afterwards.")
    plan.unknown.append("Which script each installer runs, and any that "
                        "turn out to have none, which are left for you.")


def _amipi603(config: builder.BuildConfig, plan: Plan) -> None:
    """The AmiPi603 route: the card is made by its own card maker."""
    card = plan.target_size if config.target_is_device else None
    system, work = amipi603.fitted_sizes(card, config.amipi603_system_mb,
                                         config.amipi603_work_mb)
    tag = config.amipi603_tag or "the newest release"
    plan.notes += [
        f"{amipi603.LABEL}: the whole card is made by AmiPi603's own card "
        f"maker ({amipi603.LICENCE}, {amipi603.HOME_PAGE}). The Emu68, "
        f"AmigaOS 3.x layout, packages, drives and installers of this "
        f"program play no part.",
        f"AmiPi603 {tag}, {config.amipi603_video.upper()} video, "
        f"{config.amipi603_network} network"
        + (", remote console on (no password)" if config.amipi603_console
           else ""),
        amipi603.NETWORK_NOTE, amipi603.SHARE_NOTE]
    plan.partitions += [
        PlannedPartition("MBR", "1: boot", 126 * MIB, "FAT32 (0x0C)",
                         "AmiPi603 firmware, your Kickstart, Pi firmware"),
        PlannedPartition("MBR", "2: Amiga", (system + work) * MIB,
                         "Rigid Disk (0x76)")]
    plan.partitions += [
        PlannedPartition("RDB", "DH0", system * MIB, "FFS2 (DOS7)",
                         "boots; your OS4.1 FE Classic, installed"),
    ]
    if work:
        plan.partitions.append(PlannedPartition(
            "RDB", "DH1", work * MIB, "FFS2 (DOS7)", "empty"))
    if config.amipi603_updates:
        plan.notes.append("Updates, in order: " + ", ".join(
            Path(u).name for u in config.amipi603_updates))
    plan.unknown.append("The release's files, its checksums and the pinned "
                        "Raspberry Pi firmware are known only once fetched.")


def build_plan(config: builder.BuildConfig,
               target_size: int | None = None) -> Plan:
    """The plan for ``config``. Nothing is written, unmounted or fetched.

    ``target_size`` is the target's size where the caller already has it;
    otherwise it is read from a device or an image file that exists.
    """
    if config.drives_target and not config.shape_problems():
        plan = build_plan(config.boot_card_part(), target_size)
        plan.companion = build_plan(config.drives_part())
        plan.task = "Boot card of a split build"
        plan.companion.task = "Amiga drives of a split build"
        plan.problems = config.validate()
        plan.concerns = config.concerns()
        plan.companion.problems = plan.companion.concerns = []
        return plan
    task = config.task
    plan = Plan(config.mode, task.value if task else config.mode.value,
                config.target)
    plan.problems = config.validate()
    plan.concerns = config.concerns()
    if config.mode is builder.BuildMode.AMIPI603:
        plan.target_size = target_size if target_size is not None \
            else _target_size(config)
        _amipi603(config, plan)
        return plan
    if config.mode is builder.BuildMode.EXPORT \
            or config.mode in builder.COPY_MODES:
        _partitions(config, None, plan)
        return plan
    plan.target_size = target_size if target_size is not None \
        else _target_size(config)
    _partitions(config, plan.target_size, plan)
    if task is None or task.writes_boot_partition:
        _boot(config, plan)
    if task is None or task.fills_drives:
        _system(config, plan)
        _software(config, plan)
        _first_boot(config, plan)
    return plan
