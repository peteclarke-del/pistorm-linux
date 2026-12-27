"""The record of imager-installed software kept on the card.

``S:PiStorm-Installed`` starts with a text a person reads on the Amiga.  After
it comes a block of ``;@`` lines, which are comments to AmigaDOS and to anyone
reading, that name every package the imager installed, each file with its size
and SHA-1, the drawers the install made, and the exact User-Startup lines it
added.  That block is what makes a removal safe: a file is deleted only when
its bytes are still the ones that were written.

Cards written before the block existed carry only the readable text.  They
parse as ``legacy``: the labels are known, nothing can be matched to a file.
"""
from __future__ import annotations

import dataclasses
import hashlib

MANIFEST_PATH = "S/PiStorm-Installed"
MARK = ";@"
FORMAT = "2"


@dataclasses.dataclass
class InstalledPackage:
    key: str
    label: str = ""
    when: str = ""
    #  path relative to the drive -> (size, sha1 hex)
    files: dict[str, tuple[int, str]] = dataclasses.field(default_factory=dict)
    dirs: list[str] = dataclasses.field(default_factory=list)
    startup: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class InstalledSet:
    packages: dict[str, InstalledPackage] = dataclasses.field(default_factory=dict)
    #  Labels from a record with no machine-readable block.
    legacy_labels: list[str] = dataclasses.field(default_factory=list)
    present: bool = False

    @property
    def legacy(self) -> bool:
        return self.present and not self.packages

    @property
    def keys(self) -> list[str]:
        return list(self.packages)


def digest(data: bytes) -> tuple[int, str]:
    return len(data), hashlib.sha1(data).hexdigest()


def _clean(text: str) -> str:
    return text.replace("\t", " ").replace("\n", " ").replace("\r", " ")


def render(packages: list[InstalledPackage]) -> list[str]:
    """The ``;@`` lines for these packages."""
    if not packages:
        return []
    out = [MARK + "imager\t" + FORMAT]
    for package in packages:
        out.append(f"{MARK}pkg\t{_clean(package.key)}\t{_clean(package.when)}"
                   f"\t{_clean(package.label)}")
        out += [f"{MARK}dir\t{_clean(path)}" for path in package.dirs]
        out += [f"{MARK}file\t{_clean(path)}\t{size}\t{sha}"
                for path, (size, sha) in package.files.items()]
        out += [f"{MARK}ustart\t{_clean(line)}" for line in package.startup]
    return out


def parse(text: str) -> InstalledSet:
    """Read a manifest's text.  The result is empty and not ``present`` for
    text with nothing to read."""
    found = InstalledSet(present=True)
    current: InstalledPackage | None = None
    blank, candidate = False, None
    for raw in text.splitlines():
        if raw.startswith(MARK):
            fields = raw[len(MARK):].split("\t")
            kind = fields[0]
            if kind == "pkg" and len(fields) >= 4:
                current = InstalledPackage(fields[1], fields[3], fields[2])
                found.packages[current.key] = current
            elif current is None:
                continue
            elif kind == "dir" and len(fields) >= 2:
                current.dirs.append(fields[1])
            elif kind == "file" and len(fields) >= 4 and fields[2].isdigit():
                current.files[fields[1]] = (int(fields[2]), fields[3])
            elif kind == "ustart" and len(fields) >= 2:
                current.startup.append(fields[1])
            continue
        #  Version 1 put a "; Label" comment after a blank line, then the
        #  package's paths.  A comment with no path under it is prose.
        if not raw.strip():
            blank, candidate = True, None
        elif raw.startswith(";"):
            if blank and not raw.startswith(";     "):
                candidate = raw[1:].strip()
            blank = False
        else:
            if candidate and candidate not in found.legacy_labels:
                found.legacy_labels.append(candidate)
            blank = False
            candidate = None
    if found.packages:
        found.legacy_labels = []
    return found


def read(volume) -> InstalledSet:
    """The record on ``volume``, or an empty set when there is none."""
    entry = volume.find(MANIFEST_PATH)
    if entry is None or entry.is_dir:
        return InstalledSet()
    data = volume.read_file(entry)
    return parse(data.decode("latin-1"))


def describe(packages: list[InstalledPackage],
             kept: list[tuple[str, str, str]] = (),
             carried: list[str] = ()) -> str:
    """The whole record text for ``packages``: the part a person reads, then
    the ``;@`` block.  ``kept`` is ``(label, path, why)`` for files left
    behind by a removal."""
    out = [
        "; What the PiStorm imager put on this card.",
        ";",
        "; AmigaOS has no uninstaller, so to take a package off by hand,",
        "; delete the paths listed under it:",
        ";",
        ";     Delete SYS:<path>          for a file",
        ";     Delete SYS:<path> ALL      for a drawer",
        ";",
        "; Paths are relative to the drive this file is on.",
    ]
    for package in packages:
        out += ["", f"; {package.label or package.key}"]
        inside = [d.lower() + "/" for d in package.dirs]
        for drawer in package.dirs:
            count = sum(1 for p in package.files
                        if p.lower().startswith(drawer.lower() + "/"))
            out.append(f"{drawer}  ; whole drawer, {count} "
                       f"file{'' if count == 1 else 's'}")
        out += [path for path in package.files
                if not any(path.lower().startswith(d) for d in inside)
                and path.lower() not in {d.lower() + ".info"
                                         for d in package.dirs}]
        if package.startup:
            out.append("; lines in S:User-Startup, between")
            out.append(f";     ;BEGIN pistorm:{package.key} and "
                       f";END pistorm:{package.key}")
    out += list(carried)
    if kept:
        out += ["", "; Left on the card when software was removed, because",
                "; they were not as the imager wrote them:"]
        out += [f";     {path}  ({label}: {why})" for label, path, why in kept]
    if packages:
        out += ["", "; Below, for the PiStorm imager's own use when it adds or",
                "; takes software off this card.  Leave it as it is."]
        for line in render(packages):
            out.append(line)
    return "\n".join(out) + "\n"
