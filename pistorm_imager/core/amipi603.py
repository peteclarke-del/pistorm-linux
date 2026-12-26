"""AmigaOS 4.1 on an A1200, made by AmiPi603's own card maker.

AmiPi603 (https://github.com/itk80/AmiPi603, MPL-2.0, by itk80) is a firmware
built on Emu68 that adds PowerPC 603e and Blizzard PPC emulation, so an A1200
boots AmigaOS 4.1 Final Edition Classic to Workbench over HDMI. It is preview
software and is only known to work on an A1200 with a PiStorm32-lite and a
Raspberry Pi 4.

Nothing of it is kept in this project. At build time the chosen release's
artifacts (firmware and drivers) and the card maker's Python source are
fetched from the author into the download cache and checked. The card maker
runs in a private virtual environment in the cache, as the user and never as
root, from the user's own OS4.1 disc and Kickstart; its image is then written
to the card, or kept as the output file.

The pinned Raspberry Pi firmware the card maker downloads is kept in the
cache as well, so later builds need no network.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from . import emu68, iso9660
from .util import MIB, Progress, human_size

HOME_PAGE = "https://github.com/itk80/AmiPi603"
LICENCE = "MPL-2.0"
LICENCE_URL = "https://github.com/itk80/AmiPi603/blob/main/LICENSE"
API = "https://api.github.com/repos/itk80/AmiPi603/releases"
LABEL = "AmigaOS 4.1 FE via AmiPi603 (preview)"

SHARE_NOTE = ("Do not share the image or the card: it contains your "
              "Kickstart and AmigaOS 4.1.")
NETWORK_NOTE = ("The first build needs the network: it fetches AmiPi603, "
                "sets up a private Python environment with the packages its "
                "card maker needs (from PyPI) and downloads the pinned "
                "Raspberry Pi firmware. All three are kept in the cache, so "
                "later builds work offline.")
CONSOLE_WARNING = ("The remote console has no password: anyone on the "
                   "network can use it.")
PREVIEW_NOTE = ("AmiPi603 is preview software; every release so far is a "
                "pre-release. Joining Wi-Fi is not verified upstream, and "
                "one PAL A1200 is reported to freeze after Workbench.")

MACHINE = "a1200"
VARIANT = "pistorm32lite"
PI = "pi4"

VIDEO = ("pal", "ntsc")
NETWORKS = ("ethernet", "wifi")
KICKSTART_SIZE = 512 * 1024
DEFAULT_SYSTEM_MB = 2048            # the card maker's own default
MIN_SYSTEM_MB = 32
MIN_WORK_MB = 16
MAX_TOTAL_MB = 128000
#  The card maker puts the first Amiga partition 128 MiB into the card.
RESERVED_MB = 128
#  Left unused when a size is fitted to a card: cards sold as one size are a
#  little smaller than another maker's.
SLACK_MB = 8

#  Python versions the card maker's pinned packages are tested with.
PYTHONS = ("python3.12", "python3.11")
MAX_ARCHIVE = 64 * MIB
MAX_UNPACKED = 256 * MIB

#  What the release's artifacts must hold for the card maker.
ARTIFACT_FILES = ("AmiPi603.img", "minirom.bin", "emu68.dtbo",
                  "amigappc-sd.device", "AmigaPPCRTG.card",
                  "W3D_AmigaPPC.library", "amigappc-net.device", "wifistatus")
#  Paths the card maker reads from the disc; the Classic FE disc has them.
DISC_PATHS = ("Kickstart/KickLayout-A1200", "Installation-Files/RTG",
              "Installation-Support/BuildScreenModePrefs")


class AmiPiError(Exception):
    """AmiPi603 could not be fetched, set up or run."""


# ------------------------------------------------------------------ gating

def unavailable(machine_key: str, variant: str, pi_model: str) -> list[str]:
    """Why AmiPi603 is not offered for this hardware; empty when it is."""
    reasons = []
    if machine_key != MACHINE:
        reasons.append("AmiPi603 is only validated on an Amiga 1200.")
    if variant != VARIANT:
        reasons.append("AmiPi603 needs a PiStorm32-lite board.")
    if pi_model == "cm4":
        reasons.append("A Compute Module 4 gave SD card errors with "
                       "AmiPi603; it needs a Raspberry Pi 4B or 400.")
    elif pi_model != PI:
        reasons.append("AmiPi603 needs a Raspberry Pi 4B or 400, and the Pi "
                       "on the board is not stated as one.")
    return reasons


# ---------------------------------------------------------------- releases

@dataclasses.dataclass
class Asset:
    url: str
    size: int
    sha256: str = ""


@dataclasses.dataclass
class Release:
    tag: str
    prerelease: bool
    published: str
    assets: dict[str, Asset]

    @property
    def version(self) -> str:
        return self.tag.lstrip("v")

    def display(self) -> str:
        return f"{self.tag}  {self.published}" + (
            "  (pre-release)" if self.prerelease else "")

    def to_json(self) -> dict:
        return {"tag": self.tag, "prerelease": self.prerelease,
                "published": self.published,
                "assets": {n: dataclasses.asdict(a)
                           for n, a in self.assets.items()}}

    @classmethod
    def from_json(cls, data: dict) -> "Release":
        return cls(data["tag"], bool(data["prerelease"]), data["published"],
                   {n: Asset(**a) for n, a in data["assets"].items()})


def parse_releases(payload: list) -> list[Release]:
    out = []
    for item in payload:
        if item.get("draft"):
            continue
        assets = {}
        for a in item.get("assets", []):
            digest = a.get("digest") or ""
            assets[a["name"]] = Asset(
                a["browser_download_url"], int(a["size"]),
                digest.split(":", 1)[1] if digest.startswith("sha256:")
                else "")
        out.append(Release(item["tag_name"], bool(item.get("prerelease")),
                           (item.get("published_at") or "")[:10], assets))
    return out


def fetch_releases(limit: int = 12) -> list[Release]:
    """The newest releases, from GitHub. Raises OSError when it cannot."""
    with emu68._urlopen(f"{API}?per_page={limit}") as response:
        return parse_releases(json.loads(response.read().decode("utf-8")))


def artifacts_name(release: Release, video: str) -> str:
    return f"AmiPi603-{release.version}-{video}.zip"


def source_url(tag: str) -> str:
    return f"https://github.com/itk80/AmiPi603/archive/refs/tags/{tag}.tar.gz"


def cache_root() -> Path:
    path = emu68.cache_dir() / "amipi603"
    path.mkdir(parents=True, exist_ok=True)
    #  The card maker's environment is made inside it, as the user.
    own(path, deep=False)
    return path


def _tag_key(tag: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def cached_releases() -> list[Release]:
    """Releases whose details were kept by an earlier build, newest first."""
    found = []
    for meta in cache_root().glob("*/release.json"):
        try:
            found.append(Release.from_json(json.loads(meta.read_text())))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda r: _tag_key(r.tag), reverse=True)


def resolve_release(tag: str, progress: Progress) -> Release:
    """The release to build from: ``tag``, or the newest when it is empty."""
    try:
        releases = fetch_releases()
    except (OSError, ValueError, urllib.error.URLError) as error:
        releases = cached_releases()
        if not releases:
            raise AmiPiError(
                f"AmiPi603's releases could not be listed ({error}). The "
                f"first build needs the network.") from error
        progress.log(f"  AmiPi603: releases not listed ({error}); using "
                     f"what the cache holds")
    for release in releases:
        if not tag or release.tag == tag:
            return release
    raise AmiPiError(f"AmiPi603 has no release {tag!r}.")


# ----------------------------------------------------------------- fetching

def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_file(url: str, target: Path, size: int, sha256: str,
               progress: Progress) -> str:
    """Download ``url`` to ``target`` and return its sha256.

    A cached copy that matches what the author published is reused. Where the
    author publishes nothing to check against (a tag's source archive), the
    cached copy is kept as it is, so a later build uses the same bytes.
    """
    if target.is_file() and target.stat().st_size > 0:
        have = sha256_of(target)
        if (not sha256 or have == sha256) \
                and (not size or target.stat().st_size == size):
            progress.log(f"  AmiPi603: using cached {target.name}")
            return have
        target.unlink()
    progress.log(f"  AmiPi603: downloading {url}")
    part = target.with_suffix(target.suffix + ".part")
    digest = hashlib.sha256()
    written = 0
    try:
        with emu68._urlopen(url, timeout=60) as response, \
                open(part, "wb") as out:
            while True:
                progress.check_cancelled()
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_ARCHIVE:
                    raise AmiPiError(f"{target.name} is larger than "
                                     f"expected")
                out.write(chunk)
                digest.update(chunk)
        if size and written != size:
            raise AmiPiError(f"{target.name} is {written} bytes; GitHub "
                             f"lists {size}")
        if sha256 and digest.hexdigest() != sha256:
            raise AmiPiError(f"{target.name} does not match the checksum "
                             f"GitHub lists for it")
    except (OSError, urllib.error.URLError) as error:
        part.unlink(missing_ok=True)
        raise AmiPiError(f"{url} could not be downloaded: {error}") \
            from error
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    part.replace(target)
    progress.log(f"  AmiPi603: {target.name} {human_size(written)}, sha256 "
                 f"{digest.hexdigest()[:16]}")
    return digest.hexdigest()


def _safe_name(name: str) -> bool:
    inside = PurePosixPath(name)
    return not inside.is_absolute() and ".." not in inside.parts


def unpack_zip(archive: Path, into: Path) -> Path:
    """Unpack an artifacts zip into an empty folder; the release folder."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            infos = bundle.infolist()
            if sum(i.file_size for i in infos) > MAX_UNPACKED:
                raise AmiPiError(f"{archive.name} unpacks to more than "
                                 f"expected")
            for info in infos:
                if not _safe_name(info.filename):
                    raise AmiPiError(f"{archive.name} holds an unsafe "
                                     f"path: {info.filename}")
            bundle.extractall(into)
    except zipfile.BadZipFile as error:
        raise AmiPiError(f"{archive.name} is not a valid zip archive") \
            from error
    return _only_folder(into, archive.name)


def unpack_source(archive: Path, into: Path) -> Path:
    """Unpack a tag's source archive into an empty folder; the card maker's
    folder inside it."""
    try:
        with tarfile.open(archive) as bundle:
            members = bundle.getmembers()
            if sum(m.size for m in members) > MAX_UNPACKED:
                raise AmiPiError(f"{archive.name} unpacks to more than "
                                 f"expected")
            for member in members:
                if not _safe_name(member.name) \
                        or not (member.isfile() or member.isdir()):
                    raise AmiPiError(f"{archive.name} holds an unsafe "
                                     f"entry: {member.name}")
            bundle.extractall(into, filter="data")
    except tarfile.TarError as error:
        raise AmiPiError(f"{archive.name} is not a valid archive") from error
    root = _only_folder(into, archive.name)
    folder = root / "tools" / "mkcard"
    for name in ("amipi603-mkcard.py", "requirements.txt",
                 "firmware-pins.json"):
        if not (folder / name).is_file():
            raise AmiPiError(
                f"AmiPi603's card maker is not laid out as this program "
                f"expects (missing tools/mkcard/{name}); this program needs "
                f"an update before it can use this release.")
    return folder


def _only_folder(into: Path, label: str) -> Path:
    folders = [p for p in into.iterdir() if p.is_dir()]
    if len(folders) != 1:
        raise AmiPiError(f"{label} does not hold one release folder")
    return folders[0]


def check_artifacts(folder: Path) -> None:
    missing = [n for n in ARTIFACT_FILES
               if not (folder / n).is_file() or not (folder / n).stat().st_size]
    if missing:
        raise AmiPiError(f"The AmiPi603 release is missing "
                         f"{', '.join(missing)}.")


# ------------------------------------------------------------ environment

def find_python() -> str:
    """An interpreter the card maker's pinned packages support."""
    for name in PYTHONS:
        found = shutil.which(name)
        if found:
            return found
    if sys.version_info[:2] in ((3, 11), (3, 12)):
        return sys.executable
    raise AmiPiError("AmiPi603's card maker needs Python 3.11 or 3.12, and "
                     "neither is installed.")


def _drop() -> dict:
    """Arguments that run a child as the user, not as root.

    A card is written as root, and the card maker runs code fetched from
    the internet. It runs as whoever asked for the build.
    """
    if os.geteuid() != 0:
        return {}
    uid = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID") or ""
    if not uid.isdigit() or int(uid) == 0:
        raise AmiPiError("AmiPi603's card maker is not run as root. Run the "
                         "build as your own user, or through the window.")
    import pwd                                              # noqa: PLC0415
    gid = pwd.getpwuid(int(uid)).pw_gid
    return {"user": int(uid), "group": gid, "extra_groups": []}


def own(path: Path, deep: bool = True) -> None:
    """Make ``path``, and by default what is under it, belong to the user,
    as root."""
    if os.geteuid() != 0:
        return
    who = _drop()
    for item in [path, *(path.rglob("*") if deep else [])]:
        try:
            os.lchown(item, who["user"], who["group"])
        except OSError:
            continue


def _env(home: Path) -> dict:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home), "TMPDIR": str(home),
            "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1"}


def run_logged(argv: list[str], progress: Progress, *, cwd: Path,
               home: Path, stdin: str = "") -> None:
    """Run a command as the user, and stream what it prints into the log."""
    progress.log("  $ " + " ".join(argv))
    proc = subprocess.Popen(
        argv, cwd=cwd, env=_env(home), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        errors="replace", start_new_session=True, **_drop())
    tail: list[str] = []
    try:
        if stdin:
            proc.stdin.write(stdin)
        proc.stdin.close()
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                progress.log("  " + line)
                tail = (tail + [line])[-6:]
            progress.check_cancelled()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stdout.close()
    code = proc.wait()
    if code != 0:
        raise AmiPiError(f"{Path(argv[0]).name} stopped with status {code}"
                         + (": " + tail[-1] if tail else ""))


def ensure_venv(folder: Path, base: Path, progress: Progress,
                python: str | None = None) -> Path:
    """The private environment holding the card maker's pinned packages.

    One per requirements file, so a release with other pins gets its own.
    Needs the network the first time; the finished environment is kept.
    """
    wanted = (folder / "requirements.txt").read_bytes()
    interpreter = python or find_python()
    key = hashlib.sha256(wanted + interpreter.encode()).hexdigest()[:12]
    venv = base / f"venv-{key}"
    python_in = venv / "bin" / "python"
    if (venv / "ready").is_file() and python_in.is_file():
        progress.log("  AmiPi603: using the cached Python environment")
        return python_in
    if venv.exists():
        shutil.rmtree(venv)
    progress.log("  AmiPi603: setting up a Python environment (network "
                 "needed the first time)")
    home = base / "home"
    home.mkdir(exist_ok=True)
    own(home)
    try:
        run_logged([interpreter, "-I", "-m", "venv", str(venv)], progress,
                   cwd=base, home=home)
    except AmiPiError as error:
        raise AmiPiError(
            "Could not make the Python environment. Install the venv "
            "package for it (python3.12-venv or python3.11-venv, or "
            f"python3-venv) and build again. ({error})") from None
    packages = ", ".join(
        line.split("#")[0].strip() for line in
        (folder / "requirements.txt").read_text().splitlines()
        if line.split("#")[0].strip())
    try:
        run_logged([str(python_in), "-I", "-m", "pip", "install", "-r",
                    str(folder / "requirements.txt")], progress, cwd=base,
                   home=home)
    except AmiPiError as error:
        raise AmiPiError(
            f"Installing the card maker's Python packages ({packages}) "
            f"needs the network the first time. Check the connection and "
            f"build again. ({error})") from None
    run_logged([str(python_in), "-I", "-c",
                "from amitools.tools import rdbtool, xdftool; "
                "import pyfatfs"], progress, cwd=base, home=home)
    (venv / "ready").write_text(key + "\n")
    return python_in


def firmware_complete(folder: Path, firmware: Path) -> bool:
    """Whether the pinned firmware is all in the cache, so none is fetched."""
    try:
        pins = json.loads((folder / "firmware-pins.json").read_text())
        names = [n for group in ("boot", "wifi") for n in pins[group]]
    except (OSError, ValueError, KeyError):
        return False
    return all((firmware / n).is_file() for n in names)


# ------------------------------------------------------------------ inputs

def iso_problems(path: str) -> list[str]:
    """What is wrong with the chosen disc, read without extracting it."""
    try:
        with open(path, "rb") as handle:
            disc = iso9660.IsoImage(handle)
            absent = [p for p in DISC_PATHS if disc.find(p) is None]
    except (OSError, iso9660.Iso9660Error, ValueError, struct.error):
        return [f"{Path(path).name} is not an ISO 9660 disc image."]
    if absent:
        return [f"{Path(path).name} is not the AmigaOS 4.1 Final Edition "
                f"Classic disc: it has no {', '.join(absent)}."]
    return []


def kickstart_problems(path: str) -> list[str]:
    """AmiPi603 takes one 512 KB Kickstart 3.x ROM, as a plain file."""
    try:
        size = Path(path).stat().st_size
    except OSError:
        return [f"Kickstart not found: {path}"]
    if size != KICKSTART_SIZE:
        return [f"{Path(path).name} is {human_size(size)}; AmiPi603 needs a "
                f"512 KB Kickstart 3.x ROM."]
    return []


def fitted_sizes(card: int | None, system_mb: int, work_mb: int
                 ) -> tuple[int, int]:
    """The system and Work sizes in MiB, with what is unset fitted to the
    card, or the card maker's own default where there is no card."""
    if system_mb:
        return system_mb, work_mb
    if card is None:
        return DEFAULT_SYSTEM_MB, work_mb
    room = card // MIB - RESERVED_MB - SLACK_MB
    return min(room - work_mb, MAX_TOTAL_MB - work_mb), work_mb


def size_problems(card: int | None, system_mb: int, work_mb: int
                  ) -> list[str]:
    problems = []
    if system_mb < 0 or work_mb < 0:
        return ["A size cannot be negative."]
    if work_mb and work_mb < MIN_WORK_MB:
        problems.append(f"The Work drive is {work_mb} MB; it is at least "
                        f"{MIN_WORK_MB} MB, or none.")
    system, work = fitted_sizes(card, system_mb, work_mb)
    if system < MIN_SYSTEM_MB:
        problems.append(
            f"The system drive is {system} MB; it needs at least "
            f"{MIN_SYSTEM_MB} MB, and more for OS4.1 itself"
            + (" - the card is too small." if not system_mb else "."))
    if system + work > MAX_TOTAL_MB:
        problems.append(f"The drives total {system + work} MB; the most "
                        f"AmiPi603 makes is {MAX_TOTAL_MB} MB.")
    if card is not None and system >= MIN_SYSTEM_MB \
            and (RESERVED_MB + system + work) * MIB > card:
        problems.append(
            f"The image is {RESERVED_MB + system + work} MB and the card "
            f"holds {card // MIB} MB.")
    return problems


def image_size(system_mb: int, work_mb: int) -> int:
    return (RESERVED_MB + system_mb + work_mb) * MIB


# --------------------------------------------------------------- the build

@dataclasses.dataclass
class Tools:
    """Everything the card maker runs from, once fetched."""
    python: Path
    launcher: Path
    folder: Path            # tools/mkcard
    artifacts: Path
    firmware: Path
    offline: bool
    release: str
    artifacts_sha256: str
    source_sha256: str

    @property
    def label(self) -> str:
        return (f"AmiPi603 {self.release} (preview; artifacts sha256 "
                f"{self.artifacts_sha256[:16]}, card maker sha256 "
                f"{self.source_sha256[:16]})")


@dataclasses.dataclass
class Options:
    iso: str
    kickstart: str
    video: str = "pal"
    system_mb: int = DEFAULT_SYSTEM_MB
    work_mb: int = 0
    network: str = "ethernet"
    console: bool = False
    updates: tuple[str, ...] = ()
    wifi: tuple[str, str] | None = None


def launcher_path() -> Path:
    return Path(__file__).with_name("amipi603_launch.py")


def card_maker_argv(tools: Tools, options: Options, output: Path
                    ) -> list[str]:
    """The command that runs the card maker."""
    argv = [str(tools.python), "-I", "-u", str(tools.launcher),
            str(tools.folder)]
    if options.network == "wifi":
        argv.append("--wifi-stdin")
    argv += ["--iso", options.iso, "--kickstart", options.kickstart,
             "--artifacts", str(tools.artifacts), "--output", str(output),
             "--firmware-dir", str(tools.firmware)]
    if tools.offline:
        argv.append("--offline")
    for update in options.updates:
        argv += ["--update", update]
    argv += ["--system-mb", str(options.system_mb)]
    if options.work_mb:
        argv += ["--install-mb", str(options.work_mb)]
    argv += ["--network", options.network]
    if options.console:
        argv.append("--console")
    return argv


def prepare_tools(tag: str, video: str, progress: Progress) -> Tools:
    """Fetch and check the release, and set up the environment to run it."""
    release = resolve_release(tag, progress)
    base = cache_root()
    where = base / release.tag
    where.mkdir(exist_ok=True)
    (where / "release.json").write_text(json.dumps(release.to_json()))
    name = artifacts_name(release, video)
    asset = release.assets.get(name)
    if asset is None:
        raise AmiPiError(f"AmiPi603 {release.tag} has no {name}.")
    zip_sha = fetch_file(asset.url, where / name, asset.size, asset.sha256,
                         progress)
    src_sha = fetch_file(source_url(release.tag), where / "source.tar.gz", 0,
                         "", progress)
    art_dir = where / f"artifacts-{video}-{zip_sha[:12]}"
    if not art_dir.is_dir():
        staging = Path(tempfile.mkdtemp(prefix="unpack-", dir=where))
        try:
            check_artifacts(unpack_zip(where / name, staging))
            shutil.move(str(_only_folder(staging, name)), art_dir)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    src_dir = where / f"source-{src_sha[:12]}"
    if not src_dir.is_dir():
        staging = Path(tempfile.mkdtemp(prefix="unpack-", dir=where))
        try:
            unpack_source(where / "source.tar.gz", staging)
            shutil.move(str(_only_folder(staging, "source.tar.gz")), src_dir)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    folder = next(src_dir.glob("tools/mkcard"))
    check_artifacts(art_dir)
    firmware = base / "firmware"
    firmware.mkdir(exist_ok=True)
    own(firmware)
    python = ensure_venv(folder, base, progress)
    return Tools(python, launcher_path(), folder, art_dir, firmware,
                 firmware_complete(folder, firmware), release.tag, zip_sha,
                 src_sha)


def make_image(tools: Tools, options: Options, work: Path,
               progress: Progress) -> Path:
    """Run the card maker; the image it made, inside ``work``."""
    output = work / "card.img"
    home = work / "home"
    home.mkdir()
    own(work)
    progress.step("Making the card image with AmiPi603's card maker")
    secret = ""
    if options.network == "wifi" and options.wifi:
        secret = json.dumps(list(options.wifi)) + "\n"
    run_logged(card_maker_argv(tools, options, output), progress, cwd=work,
               home=home, stdin=secret)
    if not output.is_file() or output.stat().st_size == 0:
        raise AmiPiError("The card maker finished without making an image.")
    return output


# ------------------------------------------------------------- validation

#  Settings that belong to the imager's own card, and so mean nothing here.
#  Each is refused, with the sentence, rather than ignored.
_NOT_HERE = (
    ("package_keys", "Software packages do not apply: AmiPi603 makes the "
     "whole card."),
    ("boot_addons", "Boot partition add-ons do not apply: AmiPi603 makes "
     "the boot partition."),
    ("os_cd", "An AmigaOS 3.x disc does not apply: the card boots "
     "AmigaOS 4.1."),
    ("install_amigaos", "Installing AmigaOS 3.x from floppy images does not "
     "apply."),
    ("adf_folder", "Workbench floppy images do not apply."),
    ("kernel_key", "An Emu68 kernel does not apply: AmiPi603 brings its "
     "own."),
    ("emu68_archive", "An Emu68 archive does not apply: AmiPi603 brings "
     "its own."),
    ("emu68_prepared_dir", "An Emu68 folder does not apply."),
    ("release_tag", "An Emu68 release does not apply: AmiPi603 brings its "
     "own."),
    ("drives_target", "A second target for the drives does not apply."),
    ("boot_only", "A boot card only does not apply."),
    ("amiga_only", "Drives only do not apply."),
    ("boingbag_archives", "BoingBags do not apply."),
    ("famios_licence_accepted", "FamiOS does not apply: it is for "
     "AmigaOS 3.2."),
    ("source_image", "A source image does not apply."),
    ("hdf_image", "An Amiga hard disk image does not apply."),
    ("extra_boot_files", "Extra boot files do not apply."),
    ("output_hdf", "A drive image output does not apply."),
)


#  The settings an AmiPi603 build reads or that only choose where it goes.
#  Every other setting belongs to the imager's own card.
_KEPT = frozenset({
    "mode", "target", "target_is_device", "cache_root", "variant",
    "machine_key", "pi_model", "kickstart_path", "wifi_ssid",
    "wifi_password", "installers", "install_emu68"})


def _foreign_fields(config) -> list[str]:
    return [f.name for f in dataclasses.fields(config)
            if f.name not in _KEPT and not f.name.startswith("amipi603_")]


def without_own_settings(config):
    """``config`` with every setting of the imager's own card put back to its
    default, for a window that carries them from other pages."""
    base = type(config)()
    return dataclasses.replace(
        config, **{name: getattr(base, name) for name in _foreign_fields(config)})


def foreign_problems(config) -> list[str]:
    """One sentence for each setting of the imager's own card that is set."""
    base = type(config)()
    said = {field for field, _ in _NOT_HERE}
    out = []
    for field, sentence in _NOT_HERE:
        if getattr(config, field):
            out.append(sentence)
    for name in _foreign_fields(config):
        if name in said or name == "installers":
            continue
        if getattr(config, name) != getattr(base, name):
            out.append(f"The setting '{name}' belongs to the imager's own "
                       f"card and does not apply: AmiPi603 makes the "
                       f"whole card.")
    return out


def config_problems(config) -> list[str]:
    """Everything about an AmiPi603 build that stops it."""
    problems = unavailable(config.machine_key, config.variant,
                           config.pi_model)
    problems += foreign_problems(config)
    if config.installers != "now":
        problems.append("A first-boot or installer choice does not apply: "
                        "the card boots a finished system.")
    if not config.target:
        problems.append("No target selected.")
    if not config.amipi603_iso:
        problems.append("No AmigaOS 4.1 FE Classic ISO chosen.")
    elif not Path(config.amipi603_iso).is_file():
        problems.append(f"ISO not found: {config.amipi603_iso}")
    else:
        problems += iso_problems(config.amipi603_iso)
    if not config.kickstart_path:
        problems.append("No Kickstart chosen: AmiPi603 needs a 512 KB "
                        "Kickstart 3.x ROM.")
    else:
        problems += kickstart_problems(config.kickstart_path)
    for update in config.amipi603_updates:
        if not Path(update).is_file():
            problems.append(f"Update not found: {update}")
        elif not update.lower().endswith(".lha"):
            problems.append(f"{Path(update).name} is not an .lha update.")
    if config.amipi603_video not in VIDEO:
        problems.append("The video mode is PAL or NTSC.")
    if config.amipi603_network not in NETWORKS:
        problems.append("The network is ethernet or Wi-Fi.")
    if config.amipi603_network == "wifi":
        if not config.wifi_ssid or not config.wifi_password:
            problems.append("Wi-Fi needs a network name and a password "
                            "(a saved job does not keep the password).")
        else:
            for what, value in (("network name", config.wifi_ssid),
                                ("password", config.wifi_password)):
                if value != value.strip() or "," in value \
                        or not all(32 <= ord(c) < 127 for c in value):
                    problems.append(f"Wi-Fi {what}: use plain ASCII without "
                                    f"commas or leading or trailing spaces.")
            if not 8 <= len(config.wifi_password) <= 63:
                problems.append("The Wi-Fi password is 8 to 63 characters.")
    elif config.wifi_ssid or config.wifi_password:
        problems.append("A Wi-Fi network was given but the network is "
                        "ethernet.")
    return problems


def config_concerns(config) -> list[str]:
    out = [PREVIEW_NOTE, SHARE_NOTE]
    if config.amipi603_console:
        out.append(CONSOLE_WARNING)
    if config.amipi603_network == "wifi":
        out.append("Joining Wi-Fi is unverified upstream; use ethernet if "
                   "the card does not get online.")
    return out


def options_of(config, card: int | None) -> Options:
    system, work = fitted_sizes(card, config.amipi603_system_mb,
                                config.amipi603_work_mb)
    wifi = ((config.wifi_ssid, config.wifi_password)
            if config.amipi603_network == "wifi" else None)
    return Options(config.amipi603_iso, config.kickstart_path,
                   config.amipi603_video, system, work,
                   config.amipi603_network, config.amipi603_console,
                   tuple(config.amipi603_updates), wifi)


def summary(tools: Tools, options: Options) -> list[str]:
    """What the card was made from, for the build's summary."""
    return [
        f"AmiPi603 {tools.release} ({LICENCE}, preview software), "
        f"{options.video.upper()} video, system {options.system_mb} MB"
        + (f", Work {options.work_mb} MB" if options.work_mb else ""),
        f"  artifacts sha256 {tools.artifacts_sha256}",
        f"  card maker source sha256 {tools.source_sha256}",
        PREVIEW_NOTE,
        SHARE_NOTE,
    ]
