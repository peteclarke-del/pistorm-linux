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


