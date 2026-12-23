"""FamiOS: fetched from its author, checked, and laid onto a staged system.

FamiOS (https://www.radicadesign.com/famios/) is a desktop layer for
AmigaOS 3.2. Its licence lets anyone install and use it but redistribute only
the complete, unmodified official package, free of charge. So nothing of it is
kept in this project: the installer archive is downloaded from the author at
build time, into the same cache as the other downloads, and the licence and
disclaimer it carries are shown to the user, who must accept them, as the
real installer asks.

The author's Installer script has no step that needs the Amiga: it copies
files, makes some drawers, appends a few lines and adds a block to
S:User-Startup. ``install`` does the same to the system tree being staged, so
the first boot comes up with FamiOS already in place. ``stage_installer``
instead puts the whole installer on the card, for the first-boot route or for
the user to run.

The archive is unversioned and replaced in place. Its build stamp
(Files/FamiOS/Version) and the sha256 of what was used are reported so a card
can be traced to the exact files it was built from.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
import shutil
import time
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from . import amigaos, packages
from .amigacd import _Staging
from .machines import Cpu
from .util import Progress, human_size

HOME_PAGE = "https://www.radicadesign.com/famios/"
INSTALLER_URL = "https://www.radicadesign.com/famios/installer/famios-install.zip"
ARCHIVE_NAME = "famios-install.zip"

#  The archive is replaced in place, so a cached copy is trusted for a day
#  and fetched again after that, falling back to the copy if the site is
#  unreachable.
CACHE_LIFE = 24 * 3600

#  Protection bit that lets an AmigaDOS script run by name.
SCRIPT_BIT = 0x40

#  Marks of a block in S:User-Startup, as Commodore's Installer writes them.
BLOCK_BEGIN = ";BEGIN "
BLOCK_END = ";END "

#  Parts of the installer, as the Install script offers them.
PART_FAMIOS = "famios"
PART_AMIMATE = "amimate"
PART_AMIMATE_BOOT = "amimate-boot"
ALL_PARTS = (PART_FAMIOS, PART_AMIMATE, PART_AMIMATE_BOOT)

#  What the first-install step of the script leaves alone on its first
#  copy: the theme and the lists have their own rules, the .off files only
#  come on a first install.
_HELD_BACK = {"theme", "audio", "startmenu.list", "pinned.list",
              "meteo.data"}

_PREFS = ("palette", "font", "screenmode", "wbpattern")
_HOME = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")
_MENU_LINES = (
    ("FamiUpdater", "Updates|SYS:FamiOS/FamiUpdater"),
    ("FamiFTPClient", "FTP|SYS:FamiOS/FamiFTPClient"),
    ("FamiFTPServer", "Share|SYS:FamiOS/FamiFTPServer"),
    ("FamiStore", "Store|SYS:FamiOS/FamiStore||System"),
    ("FamiDebugger", "Debug|SYS:FamiOS/FamiDebugger"),
    ("FamiAssistant", "Assistant|SYS:FamiOS/FamiAssistant"),
    ("FamiPrefs", "Settings|SYS:FamiOS/FamiPrefs"),
    ("FamiFriends", "Friends|SYS:FamiOS/FamiFriends"),
)
_REQUIRED = ("Install", "Files/FamiOS", "Files/FamiOS/Legal/LICENSE.txt",
             "Files/FamiOS/Version", "DISCLAIMER.txt", "Files/Fonts",
             "Files/FamiOS.info", "Files/FamiOS/Theme", "Files/AmiMate/Programs",
             "Files/AmiMate/Profiles", "Files/AmiMate/WBStartup/AmiMate.info")
_SCRIPT_START = re.compile(rb"\s*(;|\.(KEY|BRA|KET|DEF|DOT)\b|FailAt\b)",
                           re.IGNORECASE)
_VERSION_STRING = re.compile(rb"\$VER:[^\x00]{0,60}?(\d+)\.(\d+)")


class FamiosError(Exception):
    """The installer could not be fetched, or is not laid out as expected."""


@dataclasses.dataclass(frozen=True)
class Installer:
    """An unpacked installer and what identifies it."""
    root: Path
    sha256: str
    version: str

    @property
    def label(self) -> str:
        return f"FamiOS {self.version} (sha256 {self.sha256[:16]})"


@dataclasses.dataclass
class Result:
    """What ``install`` did, for the build to carry on with."""
    #  (name, lines): blocks for S:User-Startup, in the order to write them.
    blocks: list[tuple[str, list[str]]] = dataclasses.field(
        default_factory=list)
    files: int = 0
    amissl: str = ""                #  where AmiSSL: points, as the Amiga says it


# ---------------------------------------------------------------- fetching

def cached_archive() -> Path:
    return packages.cache_dir() / ARCHIVE_NAME


def fetch(progress: Progress, refresh: bool = False,
          url: str = INSTALLER_URL) -> Path:
    """The installer archive from the author, reusing a recent cached copy."""
    target = packages.cache_dir() / ARCHIVE_NAME
    have = target.exists() and target.stat().st_size > 0
    if have and not refresh and time.time() - target.stat().st_mtime < CACHE_LIFE:
        progress.log(f"  FamiOS: using cached {target.name} "
                     f"({human_size(target.stat().st_size)})")
        return target
    progress.log(f"  FamiOS: downloading {url}")
    request = urllib.request.Request(
        url, headers={"User-Agent": packages.USER_AGENT})
    part = target.with_suffix(target.suffix + ".part")
    try:
        with urllib.request.urlopen(request, timeout=60) as response, \
                open(part, "wb") as out:
            shutil.copyfileobj(response, out)
            declared = response.headers.get("Content-Length")
        written = part.stat().st_size
        if declared is not None and written != int(declared):
            raise FamiosError(f"the download stopped early "
                              f"({human_size(written)} of "
                              f"{human_size(int(declared))})")
        if not zipfile.is_zipfile(part):
            raise FamiosError("what the site sent is not a zip archive")
    except (OSError, FamiosError) as error:
        part.unlink(missing_ok=True)
        if have:
            progress.log(f"  FamiOS: could not fetch a new copy ({error}); "
                         f"using the cached one")
            return target
        raise FamiosError(f"FamiOS could not be downloaded from {url}: "
                          f"{error}") from error
    part.replace(target)
    progress.log(f"  FamiOS: {human_size(target.stat().st_size)}")
    return target


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def unpack(archive: Path, into: Path) -> Installer:
    """Unpack the archive into an empty folder and check its layout."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            base = into.resolve()
            for name in bundle.namelist():
                inside = PurePosixPath(name)
                if inside.is_absolute() or ".." in inside.parts:
                    raise FamiosError(f"the archive holds an unsafe path: "
                                      f"{name}")
                if not (base / name).resolve().is_relative_to(base):
                    raise FamiosError(f"the archive holds an unsafe path: "
                                      f"{name}")
            bundle.extractall(into)
    except zipfile.BadZipFile as error:
        raise FamiosError(f"{archive.name} is not a valid zip archive") \
            from error
    root = _find_root(into)
    problems = [name for name in _REQUIRED if not (root / name).exists()]
    if problems:
        raise FamiosError(
            "the FamiOS installer is not laid out as this program expects "
            f"(missing: {', '.join(problems)}). The author may have changed "
            "it; this program needs an update before it can install FamiOS.")
    return Installer(root, sha256_of(archive), version_of(root))


def _find_root(folder: Path) -> Path:
    if (folder / "Install").is_file():
        return folder
    for child in sorted(p for p in folder.iterdir() if p.is_dir()):
        if (child / "Install").is_file():
            return child
    return folder


def version_of(root: Path) -> str:
    """The build stamp, for example ``2026-12-22.1439``."""
    try:
        text = (root / "Files/FamiOS/Version").read_text(
            encoding="latin-1").strip()
    except OSError:
        return ""
    return text.splitlines()[0].strip() if text else ""


def licence_text(root: Path) -> str:
    return (root / "Files/FamiOS/Legal/LICENSE.txt").read_text(
        encoding="utf-8", errors="replace")


def disclaimer_text(root: Path) -> str:
    return (root / "DISCLAIMER.txt").read_text(
        encoding="utf-8", errors="replace")


def prepare(progress: Progress, into: Path,
            refresh: bool = False) -> Installer:
    """Fetch, unpack and check the installer; log what was used."""
    installer = unpack(fetch(progress, refresh), into)
    progress.log(f"  FamiOS: build {installer.version}, "
                 f"sha256 {installer.sha256}")
    return installer


# ----------------------------------------------------------- requirements

def supported(cpu: Cpu, pistorm: bool) -> bool:
    """Whether FamiOS is offered: a PiStorm, or a 68030 or better."""
    return pistorm or cpu.generation >= 30


def requirement(cpu: Cpu, pistorm: bool) -> str:
    """The reason FamiOS cannot be used here, or an empty string."""
    if supported(cpu, pistorm):
        return ""
    return (f"FamiOS needs a 68030 or better, or a PiStorm; this machine "
            f"has a {cpu.value}.")


# ----------------------------------------------------------- startup block

def format_block(name: str, lines: list[str]) -> list[str]:
    """Lines as the Installer's startup command writes them."""
    return [BLOCK_BEGIN + name, *lines, BLOCK_END + name]


# ---------------------------------------------------------------- staging

def stage_installer(installer: Installer, system: Path, drawer: str,
                    progress: Progress | None = None) -> int:
    """Put the complete, unmodified installer in ``drawer`` on the card.

    Returns the number of files. ``drawer`` is a path inside the staged
    system tree, for example ``Storage/Install/FamiOS``.
    """
    staging = _Staging(system)
    count = 0
    for path in sorted(installer.root.rglob("*")):
        relative = path.relative_to(installer.root).as_posix()
        if path.is_dir():
            staging.drawer(f"{drawer}/{relative}")
        elif not amigaos._is_sidecar(path):
            shutil.copyfile(path, staging.file(f"{drawer}/{relative}"))
            count += 1
    if progress is not None:
        progress.log(f"  FamiOS: installer staged in {drawer} ({count} files)")
    return count


def install(installer: Installer, system: Path, cpu: Cpu, *,
            parts: tuple[str, ...] = ALL_PARTS,
            user_startup_before: bytes = b"",
            amissl_present: bool = False,
            amissl_at: tuple[Path, str] | None = None,
            wifi: bool | None = None,
            progress: Progress | None = None) -> Result:
    """Do what the Install script does on a fresh AmigaOS 3.2.

    ``system`` is the staged system tree. The S:User-Startup blocks come
    back in the result for the build to write with the others; nothing is
    written to S:User-Startup here.

    ``user_startup_before`` is what S:User-Startup holds apart from FamiOS's
    blocks, kept as the copy Remove FamiOS goes back to when the tree has no
    file of its own yet. ``amissl_present`` says an AmiSSL: assign already
    exists, so none is written; ``amissl_at`` is then required, so the files
    go where the assign points. ``amissl_at`` is a folder on another volume
    and what the Amiga calls it (for example ``Work:``'s AmiSSL drawer), used
    in the assign when one is written. ``wifi`` overrides the probe that
    decides whether AmiWifi starts at boot.
    """
    log = progress.log if progress is not None else (lambda text: None)
    staging = _Staging(system)
    result = Result()
    source = installer.root / "Files"

    def put(path: Path, relative: str, protect: int | None = None) -> None:
        target = staging.file(relative)
        shutil.copyfile(path, target)
        if protect:
            amigaos.write_sidecar(target, protect=protect)
        result.files += 1

    def copy_tree(folder: Path, relative: str, skip=lambda p: False,
                  only_missing: bool = False, scripts: bool = False) -> None:
        staging.drawer(relative)
        for path in sorted(folder.iterdir()):
            if amigaos._is_sidecar(path) or skip(path):
                continue
            inside = f"{relative}/{path.name}"
            if path.is_dir():
                copy_tree(path, inside, only_missing=only_missing)
            elif not (only_missing and staging.find(inside)):
                put(path, inside,
                    SCRIPT_BIT if scripts and _is_script(path) else None)

    def append_line(relative: str, line: str) -> None:
        found = staging.find(relative)
        text = found.read_text(encoding="latin-1") if found else ""
        if line.lower() in text.lower():
            return
        if text and not text.endswith("\n"):
            text += "\n"
        staging.file(relative).write_text(text + line + "\n",
                                          encoding="latin-1")

    if PART_FAMIOS in parts:
        _install_famios(installer, staging, put, copy_tree, append_line,
                        user_startup_before, result)
        log(f"  FamiOS: build {installer.version} laid out in SYS:FamiOS")
        _install_amissl(source, staging, cpu, amissl_present, amissl_at,
                        put, result)
        if result.amissl:
            log(f"  FamiOS: AmiSSL in {result.amissl}")
    if PART_AMIMATE in parts:
        copy_tree(source / "AmiMate/Programs", "C")
        staging.drawer("AmiMate/Profiles")
        copy_tree(source / "AmiMate/Profiles", "AmiMate/Profiles",
                  only_missing=True)
    if PART_AMIMATE_BOOT in parts:
        put(source / "AmiMate/WBStartup/AmiMate.info",
            "WBStartup/AmiMate.info")
        if wifi is None:
            wifi = _wifi_wanted(staging)
        if wifi:
            put(source / "AmiMate/WBStartup/AmiWifi.info",
                "WBStartup/AmiWifi.info")
    return result


def _is_script(path: Path) -> bool:
    """A text file with no extension that starts as a script: a comment or
    an AmigaDOS directive such as .KEY."""
    if "." in path.name:
        return False
    try:
        with open(path, "rb") as handle:
            head = handle.read(256)
    except OSError:
        return False
    return bool(_SCRIPT_START.match(head)) and b"\x00" not in head


def _install_famios(installer, staging, put, copy_tree, append_line,
                    user_startup_before: bytes, result: Result) -> None:
    files = installer.root / "Files"
    famios = files / "FamiOS"
    staging.drawer("FamiOS/Backup")

    #  First install: nothing of FamiOS is on the system yet.
    first = staging.find("FamiOS/FamiDock") is None

    if first and staging.find("FamiOS/Backup/Prefs") is None:
        staging.drawer("FamiOS/Backup/Prefs")
        envarc = staging.find("Prefs/Env-Archive/Sys")
        for name in _PREFS:
            kept = envarc / f"{name}.prefs" if envarc else None
            if kept is not None and kept.is_file():
                put(kept, f"FamiOS/Backup/Prefs/{name}.prefs")
            else:
                staging.file(f"FamiOS/Backup/Prefs/{name}.prefs.none"
                             ).write_text("\n", encoding="latin-1")

    for name in ("Home", *(f"Home/{n}" for n in _HOME)):
        staging.drawer(name)
    if staging.find("Home/Downloads.info") is None:
        put(famios / "Download.info", "Home/Downloads.info")
    append_line(".backdrop", ":Home/Downloads")

    if staging.find("FamiOS/Backup/User-Startup") is None:
        present = staging.find("S/User-Startup")
        if present is not None:
            put(present, "FamiOS/Backup/User-Startup")
        elif user_startup_before:
            staging.file("FamiOS/Backup/User-Startup").write_bytes(
                user_startup_before)

    copy_tree(famios, "FamiOS",
              skip=lambda p: p.name.lower() in _HELD_BACK
              or p.name.lower().endswith(".off"),
              scripts=True)
    copy_tree(famios / "Theme", "FamiOS/Theme")
    if first:
        for path in sorted(famios.glob("*.off")):
            put(path, f"FamiOS/{path.name}")
    for path in sorted(famios.iterdir()):
        low = path.name.lower()
        if path.is_file() and (low.endswith(".list") or low.endswith(".data")) \
                and staging.find(f"FamiOS/{path.name}") is None:
            put(path, f"FamiOS/{path.name}")

    menu = staging.find("FamiOS/StartMenu.list")
    listed = menu.read_text(encoding="latin-1") if menu else ""
    for program, line in _MENU_LINES:
        if f"SYS:FamiOS/{program}".lower() not in listed.lower():
            append_line("FamiOS/StartMenu.list", line)
            listed += line + "\n"

    copy_tree(files / "Fonts", "Fonts")
    put(files / "FamiOS.info", "FamiOS.info")
    result.blocks.append(("FamiOS", ["If Exists SYS:FamiOS/Start",
                                     "   Execute SYS:FamiOS/Start",
                                     "EndIf"]))


def _install_amissl(source: Path, staging, cpu: Cpu, present: bool,
                    at: tuple[Path, str] | None, put, result: Result) -> None:
    """AmiSSL as the Install script lays it out: only what is newer."""
    ssl = source / "AmiSSL"
    if not ssl.is_dir():
        return
    if present and at is None:
        raise ValueError("amissl_at is needed when an AmiSSL: assign exists, "
                         "so the files go where it points")
    if at is not None:
        base, assign, prefix = _Staging(at[0]), at[1], ""
    else:
        base, assign, prefix = staging, "SYS:AmiSSL", "AmiSSL"
    result.amissl = assign
    if not present:
        result.blocks.append(("AmiSSL", [f'Assign AmiSSL: "{assign}"',
                                         "Assign LIBS: AmiSSL:Libs ADD"]))

    def where(relative: str) -> str:
        return f"{prefix}/{relative}" if prefix else relative

    def copy(path: Path, relative: str) -> None:
        target = base.file(where(relative))
        shutil.copyfile(path, target)
        result.files += 1

    def newer(path: Path, relative: str) -> bool:
        have = base.find(where(relative))
        return have is None or _version(path) > _version(have)

    base.drawer(where("Libs/AmiSSL"))
    master = ssl / "Libs/amisslmaster.library"
    if master.is_file() and newer(master, "Libs/amisslmaster.library"):
        copy(master, "Libs/amisslmaster.library")
    flavour = "68060" if cpu is Cpu.M68060 else "68020-40"
    libs = ssl / "Libs/AmiSSL" / flavour
    if libs.is_dir():
        for path in sorted(libs.glob("amissl_v*.library")):
            relative = f"Libs/AmiSSL/{path.name}"
            if newer(path, relative):
                copy(path, relative)
    certs = ssl / "Certs"
    if certs.is_dir() and base.find(where("Certs")) is None:
        base.drawer(where("Certs"))
        for path in sorted(certs.rglob("*")):
            if path.is_file():
                copy(path, f"Certs/{path.relative_to(certs).as_posix()}")


def _version(path: Path) -> tuple[int, int]:
    """The version in a file's $VER: string, or (0, 0) when it has none."""
    try:
        found = _VERSION_STRING.search(path.read_bytes())
    except OSError:
        return (0, 0)
    return (int(found.group(1)), int(found.group(2))) if found else (0, 0)


def _wifi_wanted(staging) -> bool:
    """The Install script's probe for whether AmiWifi should start at boot."""
    network = (staging.find("PiStorm/Network/Network.rexx") is not None
               or staging.find("PiStorm/Online") is not None)
    return (network
            and staging.find("Devs/Networks/wifipi.device") is not None
            and staging.find("Devs/Networks/anxwifipi.device") is None
            and staging.find("Devs/Networks/anxgenet.device") is None)
