"""What a build would write, worked out without writing it.

``build_plan`` reads a :class:`~.builder.BuildConfig` and the catalogue and
describes the card: the partitions, the boot configuration, the packages with
the files they place on each drive, and the first-boot queue. It opens no
device, unmounts nothing and downloads nothing. What only an archive can say,
such as the files inside it, is listed under ``unknown`` instead of fetched.
"""
from __future__ import annotations

import dataclasses
import zipfile
from pathlib import Path

from . import bootcfg, builder, emu68, imgsrc, mbr, rdb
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


def _partitions(config: builder.BuildConfig, total: int | None,
                plan: Plan) -> None:
    mode = config.mode
    if mode is builder.BuildMode.EXPORT:
        plan.notes.append(
            f"Drives {', '.join(config.export_drives) or '(none chosen)'} are "
            f"read out of {Path(config.source_image).name} as .hdf files into "
            f"{config.export_dir}. No card is written.")
        return
    if mode is builder.BuildMode.REWRITE:
        plan.notes.append(
            f"{config.rewrite_drive} is formatted and filled again; the "
            f"partition table, the boot partition and every other drive stay "
            f"as they are.")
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
    options.apply_config(template, overlays=overlays, sd_overlay=sd_overlay)
    for setting, smallest in config.config_minimums().items():
        template.set(setting, str(smallest))
    plan.config_txt = [line for line in template.text().splitlines()
                       if line.strip() and not line.lstrip().startswith("#")]
    plan.cmdline_txt = options.cmdline(overlays=overlays,
                                       sd_overlay=sd_overlay)
    if not known:
        plan.unknown.append(RELEASE_UNREAD)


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
    if config.mode is builder.BuildMode.EXPORT:
        _partitions(config, None, plan)
        return plan
    plan.target_size = target_size if target_size is not None \
        else _target_size(config)
    _partitions(config, plan.target_size, plan)
    if task is None or task.writes_boot_partition:
        _boot(config, plan)
    return plan
