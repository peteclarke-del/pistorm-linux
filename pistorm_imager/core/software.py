"""Taking imager-installed software off a built card, and adding startup
lines to one, without touching what the user put there.

Everything here works on an :class:`amigafs.ExistingWriter` and the record in
:mod:`installed`.  A file is removed only when its bytes still hash to what
the build wrote; anything else stays and is reported.
"""
from __future__ import annotations

import dataclasses
import re

from . import amigafs, installed, packages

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


def _holds_only_drawers(writer, block: int) -> bool:
    return all(child.is_dir and _holds_only_drawers(writer, child.block)
               for child in writer.listdir(block))


def _empty_subdrawers(writer, drawer: str, named: set[str]) -> bool:
    """Remove ``drawer`` if nothing but empty drawers is left in it.  When
    something else is left, only the empty drawers the record's file paths
    run through (``named``, lower case) go; a drawer of the user's own stays.
    True when ``drawer`` is gone."""
    entry = writer.find(drawer)
    if entry is None or not entry.is_dir:
        return True
    if _holds_only_drawers(writer, entry.block):
        _delete_tree(writer, drawer, entry.block)
        return True
    _prune(writer, drawer, named)
    return False


def _delete_tree(writer, drawer: str, block: int) -> None:
    for child in writer.listdir(block):
        _delete_tree(writer, f"{drawer}/{child.name}", child.block)
    _delete_path(writer, drawer)


def _prune(writer, drawer: str, named: set[str]) -> None:
    entry = writer.find(drawer)
    for child in writer.listdir(entry.block):
        if child.is_dir:
            path = f"{drawer}/{child.name}"
            _prune(writer, path, named)
            again = writer.find(path)
            if path.lower() in named and again is not None \
                    and not writer.listdir(again.block):
                _delete_path(writer, path)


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
    named = {path.strip("/").rpartition("/")[0].lower()
             for path in package.files}
    for drawer in package.dirs:
        if _empty_subdrawers(writer, drawer, named):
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
                 kept: list[tuple[str, str, str]] = (),
                 carried: list[str] = ()) -> None:
    """Replace the record on the card with one that describes ``packages``."""
    folder = writer.find("S")
    if folder is None:
        folder = writer.makedirs("S")
    else:
        folder = folder.block
    name = installed.MANIFEST_PATH.rpartition("/")[2]
    text = installed.describe(packages, kept, carried)
    writer.replace_file(folder, name, text.encode("latin-1", "replace"))


# ------------------------------------------------------------------- planning

@dataclasses.dataclass
class Changes:
    """What a run would do to a card, and what stops it."""

    adds: list[str] = dataclasses.field(default_factory=list)
    removes: list[str] = dataclasses.field(default_factory=list)
    also: list[str] = dataclasses.field(default_factory=list)
    problems: list[str] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.adds and not self.removes


def _label(key: str) -> str:
    package = packages.CATALOGUE_BY_KEY.get(key)
    return package.label if package is not None else key


def plan_changes(add: list[str], remove: list[str], have: list[str],
                 boot_script: dict[str, str]) -> Changes:
    """Check a wish against what the card holds.

    ``add`` are packages to put on, ``remove`` to take off, ``have`` what the
    record says is there, and ``boot_script`` the packages whose install edits
    S:Startup-Sequence, which is not done or undone in place.
    """
    out = Changes()
    have_set = set(have)
    for key in [*add, *remove]:
        if key not in packages.CATALOGUE_BY_KEY:
            out.problems.append(f"Unknown software: {key}.")
    if out.problems:
        return out
    out.adds = [k for k in dict.fromkeys(add) if k not in have_set]
    out.removes = [k for k in dict.fromkeys(remove) if k in have_set]
    for key in add:
        if key in have_set:
            out.notes.append(f"{_label(key)} is on the card already.")
    for key in remove:
        if key not in have_set:
            out.notes.append(f"{_label(key)} is not on the card, so there is "
                             f"nothing to remove.")
    for key in out.adds:
        if key in out.removes:
            out.problems.append(f"{_label(key)} is both added and removed.")
    for key in out.adds + out.removes:
        if key in boot_script:
            out.problems.append(
                f"{_label(key)} needs a line in S:Startup-Sequence, which is "
                f"not added or taken out on a card that is already built; use "
                f"Rebuild.")
    after = [k for k in have if k not in out.removes] + out.adds
    for key in out.removes:
        needers = [o for o in after if packages.depends_on(o, key, after)]
        for other in needers:
            out.problems.append(
                f"{_label(other)} needs {_label(key)}. Take {_label(other)} "
                f"off as well, or keep {_label(key)}.")
    out.problems += [p for p in packages.refused_pairs(after)
                     if p not in out.problems]
    wanted = [k for k in packages.expand(out.adds, have=have)
              if k not in have_set and k not in out.adds]
    out.also = wanted
    for key in wanted:
        out.notes.append(f"{_label(key)} comes with what you added.")
    for key in have:
        if key in out.removes:
            continue
        needed_only_by = [r for r in out.removes
                          if key in packages.expand([r])[:-1]]
        if needed_only_by:
            out.notes.append(f"{_label(key)} was installed for "
                             f"{_label(needed_only_by[0])} and stays.")
    return out
