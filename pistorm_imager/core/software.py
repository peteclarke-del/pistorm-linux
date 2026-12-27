"""Taking imager-installed software off a built card, and adding startup
lines to one, without touching what the user put there.

Everything here works on an :class:`amigafs.ExistingWriter` and the record in
:mod:`installed`.  A file is removed only when its bytes still hash to what
the build wrote; anything else stays and is reported.
"""
from __future__ import annotations

import dataclasses
import re

from . import amigafs, installed

BEGIN = ";BEGIN pistorm:"
END = ";END pistorm:"
STARTUP_PATH = "S/User-Startup"
GUARD_LEVEL = 21


@dataclasses.dataclass
class RemoveReport:
    key: str
    removed: list[str] = dataclasses.field(default_factory=list)
    gone: list[str] = dataclasses.field(default_factory=list)
    kept: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    startup_removed: bool = False
    startup_note: str = ""

    @property
    def clean(self) -> bool:
        return not self.kept and not self.startup_note


def _split(path: str) -> tuple[str, str]:
    head, _, tail = path.strip("/").rpartition("/")
    return head, tail


def _parent_block(writer, directory: str) -> int | None:
    if not directory:
        return writer.root
    entry = writer.find(directory)
    return entry.block if entry is not None and entry.is_dir else None


def _delete_path(writer, path: str) -> None:
    directory, name = _split(path)
    parent = _parent_block(writer, directory)
    if parent is None:
        raise amigafs.AmigaFsError(f"{directory} is not a drawer")
    writer.delete(parent, name)


def _empty_subdrawers(writer, drawer: str) -> bool:
    """Remove empty drawers under ``drawer`` bottom-up, then ``drawer``
    itself if that leaves it empty.  True when ``drawer`` is gone."""
    entry = writer.find(drawer)
    if entry is None or not entry.is_dir:
        return True
    for child in writer.listdir(entry.block):
        if child.is_dir:
            _empty_subdrawers(writer, f"{drawer}/{child.name}")
    if writer.listdir(entry.block):
        return False
    _delete_path(writer, drawer)
    return True


def remove_package(writer, package: installed.InstalledPackage,
                   others: list[installed.InstalledPackage]
                   ) -> RemoveReport:
    """Take one recorded package off the volume."""
    report = RemoveReport(package.key)
    shared = {path.lower(): other.label or other.key
              for other in others for path in other.files}
    icons = {drawer.lower() + ".info": drawer for drawer in package.dirs}
    for path, (size, sha) in package.files.items():
        if path.lower() in icons:
            continue
        if path.lower() in shared:
            report.kept.append((path, f"also part of {shared[path.lower()]}"))
            continue
        entry = writer.find(path)
        if entry is None:
            report.gone.append(path)
            continue
        if entry.is_dir:
            report.kept.append((path, "is a drawer now"))
            continue
        if not sha or installed.digest(writer.read_file(entry)) != (size, sha):
            report.kept.append((path, "changed since it was installed"))
            continue
        try:
            _delete_path(writer, path)
            report.removed.append(path)
        except amigafs.AmigaFsError as error:
            report.kept.append((path, str(error)))
    for drawer in package.dirs:
        if _empty_subdrawers(writer, drawer):
            icon = drawer + ".info"
            recorded = package.files.get(icon)
            entry = writer.find(icon)
            if entry is not None and not entry.is_dir and recorded \
                    and installed.digest(writer.read_file(entry)) == recorded \
                    and icon.lower() not in shared:
                _delete_path(writer, icon)
                report.removed.append(icon)
        else:
            report.kept.append((drawer, "holds files that are not this "
                                        "package's"))
    _remove_startup(writer, package, report)
    return report


# --------------------------------------------------------------- User-Startup

def _read_startup(writer) -> tuple[int | None, str | None]:
    folder = writer.find("S")
    if folder is None or not folder.is_dir:
        return None, None
    entry = writer.find(STARTUP_PATH)
    if entry is None or entry.is_dir:
        return folder.block, None
    return folder.block, writer.read_file(entry).decode("latin-1")


def _block_bounds(lines: list[str], key: str) -> tuple[int, int] | None:
    begin, end = BEGIN + key, END + key
    try:
        first = next(i for i, line in enumerate(lines) if line.rstrip() == begin)
        last = next(i for i in range(first + 1, len(lines))
                    if lines[i].rstrip() == end)
    except StopIteration:
        return None
    return first, last


def _remove_startup(writer, package: installed.InstalledPackage,
                    report: RemoveReport) -> None:
    if not package.startup:
        return
    folder, text = _read_startup(writer)
    if text is None:
        return
    lines = text.split("\n")
    bounds = _block_bounds(lines, package.key)
    if bounds is None:
        report.startup_note = ("its lines in S:User-Startup are not where "
                               "they were put, so they were left")
        return
    first, last = bounds
    if [line.rstrip("\r") for line in lines[first + 1:last]] != package.startup:
        report.startup_note = ("its lines in S:User-Startup were edited, so "
                               "they were left")
        return
    del lines[first:last + 1]
    writer.replace_file(folder, "User-Startup", "\n".join(lines).encode("latin-1"))
    report.startup_removed = True


def add_startup(writer, blocks: list[tuple[str, list[str]]], level: int,
                header: str = "; Added by the PiStorm imager for the software "
                              "you chose.") -> list[str]:
    """Put each package's lines in S:User-Startup under its own markers.

    Returns the keys written.  A block already there for a key is left as it
    is.  A file that ends in the imager's own ``FailAt`` reset keeps it last,
    inside the guard; one with no guard gets one when the drive's own level is
    below it, because nothing added here may stop the boot.
    """
    folder, text = _read_startup(writer)
    if folder is None:
        folder = writer.makedirs("S")
    lines = text.split("\n") if text else []
    wanted = [(key, body) for key, body in blocks if body and
              (not key or _block_bounds(lines, key) is None)]
    if not wanted:
        return []
    new: list[str] = []
    for key, body in wanted:
        new += ([BEGIN + key, *body, END + key] if key else list(body))
    while lines and not lines[-1].strip():
        lines.pop()
    reset = None
    if lines and re.fullmatch(r"FailAt \d+", lines[-1].strip()) \
            and any(line.strip() == f"FailAt {GUARD_LEVEL}" for line in lines[:-1]):
        reset = lines.pop()
        lines += new
        lines.append(reset)
    else:
        if not text:
            lines += [header]
        if level < GUARD_LEVEL:
            new = [f"FailAt {GUARD_LEVEL}", *new, f"FailAt {level}"]
        lines += [""] * bool(lines) + new
    data = ("\n".join(lines) + "\n").encode("latin-1", "replace")
    writer.replace_file(folder, "User-Startup", data)
    return [key for key, _ in wanted if key]


def write_record(writer, packages: list[installed.InstalledPackage],
                 kept: list[tuple[str, str, str]] = ()) -> None:
    """Replace the record on the card with one that describes ``packages``."""
    folder = writer.find("S")
    if folder is None:
        folder = writer.makedirs("S")
    else:
        folder = folder.block
    name = installed.MANIFEST_PATH.rpartition("/")[2]
    text = installed.describe(packages, kept)
    writer.replace_file(folder, name, text.encode("latin-1", "replace"))
