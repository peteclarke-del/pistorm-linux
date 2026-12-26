"""Backing a card up to a compressed image, and writing one back.

A backup is a raw image of the card, compressed as ``.img.xz`` or
``.img.zst``, with a ``.sha256`` file beside it in the format ``sha256sum``
reads. The checksum covers the compressed file, so it is checked before a
single byte reaches the card.

A card is mostly empty, and the part after its last partition is usually
most of it, so a backup can stop there: the used extent, read from the
partition table - the MBR, or the Rigid Disk Block of a bare drive image.
"""
from __future__ import annotations

import dataclasses
import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path
from typing import BinaryIO, Iterator

from . import devices, imgsrc, mbr, rdb, readback
from .util import MIB, Cancelled, Progress, human_size, write_all

FORMATS = ("xz", "zst")
SUFFIXES = {"xz": ".img.xz", "zst": ".img.zst"}

#  Enough of the start of a card to hold its partition table, or the whole
#  of a Rigid Disk Block's lists.
HEAD = 4 * MIB
CHUNK = 4 * MIB


class ChecksumError(RuntimeError):
    """The backup is not the file its checksum describes."""


# ------------------------------------------------------------------ extent

def used_extent(head: bytes, total: int | None = None) -> int | None:
    """Bytes from the start of a card to the end of its last partition.

    ``head`` is the first few megabytes of the card. None means the layout
    is not one this reads - a GPT card, or no table at all - so the caller
    has to take the whole card.
    """
    try:
        table = mbr.read_table(io.BytesIO(head))
    except ValueError:
        table = None
    if table is not None:
        used = [p for p in table if not p.empty]
        if any(p.type_id == 0xEE for p in used):
            return None                       # GPT: its backup table is last
        if used:
            return _clamp(max(p.end_lba for p in used) * mbr.SECTOR, total)
    try:
        found = rdb.Rdb.read(io.BytesIO(head))
    except ValueError:
        return None
    geometry = found.geometry
    ends = [p.byte_offset(geometry) + p.size_bytes(geometry)
            for p in found.partitions]
    if not ends:
        return None
    return _clamp(max(ends), total)


def _clamp(extent: int, total: int | None) -> int:
    return min(extent, total) if total else extent


# --------------------------------------------------------------- checksums

def sidecar(image: str | Path) -> Path:
    return Path(str(image) + ".sha256")


def file_digest(path: str | Path, progress: Progress | None = None) -> str:
    digest = hashlib.sha256()
    size = os.path.getsize(path) or 1
    done = 0
    with open(path, "rb") as handle:
        while True:
            if progress:
                progress.check_cancelled()
            block = handle.read(CHUNK)
            if not block:
                break
            digest.update(block)
            done += len(block)
            if progress:
                progress.fraction(done / size)
    return digest.hexdigest()


def write_sidecar(image: Path, digest: str) -> Path:
    path = sidecar(image)
    scratch = path.with_name(path.name + ".partial")
    scratch.write_text(f"{digest}  {image.name}\n", encoding="utf-8")
    os.replace(scratch, path)
    return path


def read_sidecar(image: str | Path) -> str | None:
    """The digest the checksum file beside ``image`` records, if there is one."""
    try:
        words = sidecar(image).read_text(encoding="utf-8").split()
    except OSError:
        return None
    if not words or len(words[0]) != 64:
        return None
    return words[0].lower()


def verify(image: str | Path, progress: Progress) -> str:
    """Raise unless the file is what its checksum file says; return the digest."""
    wanted = read_sidecar(image)
    if wanted is None:
        raise ChecksumError(
            f"There is no usable checksum file beside {Path(image).name} "
            f"({sidecar(image).name}), so it cannot be checked.")
    progress.step("Checking the backup's checksum")
    actual = file_digest(image, progress)
    if actual != wanted:
        raise ChecksumError(
            f"{Path(image).name} does not match its checksum: the file is "
            f"damaged or was changed after it was made. Nothing was written.")
    progress.log(f"SHA-256 {actual}")
    return actual


# ------------------------------------------------------------------ backup

class _Compressor:
    """A compressed output file fed one chunk at a time."""

    def __init__(self, fmt: str, path: Path) -> None:
        self.proc: subprocess.Popen | None = None
        self._out = open(path, "wb")
        tool = shutil.which("xz" if fmt == "xz" else "zstd")
        if tool is None and fmt == "zst":
            self._out.close()
            raise RuntimeError("zstd is required to write .zst backups")
        if tool is None:
            import lzma                                      # noqa: PLC0415
            self._lzma = lzma.LZMACompressor(preset=3)
            return
        self._lzma = None
        argv = [tool, "-T0", "-3", "-c"] + (["-q"] if fmt == "zst" else [])
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                     stdout=self._out)

    def write(self, data: bytes) -> None:
        if self._lzma is not None:
            self._out.write(self._lzma.compress(data))
            return
        try:
            self.proc.stdin.write(data)
        except BrokenPipeError:
            raise RuntimeError("the compressor stopped early") from None

    def close(self) -> None:
        if self._lzma is not None:
            self._out.write(self._lzma.flush())
        else:
            self.proc.stdin.close()
            if self.proc.wait() != 0:
                raise RuntimeError("the compressor failed")
        self._out.flush()
        os.fsync(self._out.fileno())
        self._out.close()

    def abort(self) -> None:
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
        self._out.close()


def _chunks(head: bytes, stream: BinaryIO, limit: int | None
            ) -> Iterator[bytes]:
    """What was read ahead, then the rest of the stream, up to ``limit``."""
    done = 0
    pending = head
    while True:
        block = pending or stream.read(CHUNK)
        pending = b""
        if not block:
            return
        if limit is not None:
            block = block[:limit - done]
        if not block:
            return
        done += len(block)
        yield block


def _open_source(path: str, is_device: bool) -> tuple[BinaryIO, int | None,
                                                      subprocess.Popen | None]:
    """The card or image as a stream, how big it is, and any process to reap."""
    if is_device:
        return open(path, "rb"), devices.device_size(path), None
    source = imgsrc.inspect(path)
    stream, proc = imgsrc.open_stream(source)
    return stream, source.write_size, proc


def backup(source: str, destination: str, *, fmt: str = "xz",
           used_only: bool = False, is_device: bool = False,
           progress: Progress) -> Path:
    """Compress ``source`` into ``destination`` and write its checksum.

    Nothing is left behind on failure or cancel: the output is built under a
    temporary name and renamed into place once it is whole.
    """
    if fmt not in FORMATS:
        raise ValueError(f"unknown backup format {fmt!r}")
    out = Path(destination)
    if not out.name.endswith(SUFFIXES[fmt]):
        out = out.with_name(out.name + SUFFIXES[fmt])
    if Path(source).resolve() in (out.resolve(), Path(destination).resolve()):
        raise RuntimeError("The backup cannot be written over its own source.")
    out.parent.mkdir(parents=True, exist_ok=True)
    scratch = out.with_name(out.name + ".partial")
    stream, total, proc = _open_source(source, is_device)
    packer: _Compressor | None = None
    try:
        progress.step(f"Reading {source}")
        head = stream.read(HEAD)
        extent = used_extent(head, total)
        limit = total
        if used_only:
            if extent is None:
                progress.log("The partition layout is not one this can "
                             "read, so the whole card is backed up.")
            else:
                limit = extent
                progress.log(f"Stopping after the last partition: "
                             f"{human_size(extent)}"
                             + (f" of {human_size(total)}" if total else ""))
        packer = _Compressor(fmt, scratch)
        done = 0
        progress.step("Compressing")
        for block in _chunks(head, stream, limit):
            progress.check_cancelled()
            packer.write(block)
            done += len(block)
            if limit:
                progress.fraction(done / limit)
        packer.close()
        packer = None
        progress.step("Writing the checksum")
        digest = file_digest(scratch, progress)
        os.replace(scratch, out)
        write_sidecar(out, digest)
    except BaseException:
        if packer is not None:
            packer.abort()
        scratch.unlink(missing_ok=True)
        out_sidecar = sidecar(out)
        out_sidecar.with_name(out_sidecar.name + ".partial").unlink(
            missing_ok=True)
        raise
    finally:
        stream.close()
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    progress.step("Done")
    progress.log(f"{out.name}: {human_size(out.stat().st_size)}, "
                 f"SHA-256 {digest}")
    return out


# ----------------------------------------------------------------- restore

@dataclasses.dataclass
class BackupInfo:
    path: Path
    extent: int | None          # bytes to be written, None when unknown
    expanded: int | None        # the whole image, None when unknown

    @property
    def required(self) -> int | None:
        return self.extent or self.expanded


def inspect_backup(path: str | Path) -> BackupInfo:
    """How much of a card a backup needs: its used extent, from its table."""
    source = imgsrc.inspect(path)
    stream, proc = imgsrc.open_stream(source)
    try:
        head = stream.read(HEAD)
    finally:
        stream.close()
        if proc is not None:
            proc.kill()
            proc.wait()
    return BackupInfo(Path(path), used_extent(head, source.write_size),
                      source.write_size)


def target_capacity(target: str, is_device: bool) -> int:
    """Bytes the target can hold: a card's size, or an image file's."""
    path = Path(target)
    if not is_device and not path.exists():
        return 0
    return devices.device_size(target)


def restore(image: str, target: str, *, is_device: bool = False,
            skip_checksum: bool = False, confirmed: bool = False,
            verify_write: bool = True, progress: Progress) -> None:
    """Write a backup to a card, or to an image file standing in for one.

    The order is the safety: the checksum, then the size, then - for a card -
    the confirmation and the same checks as writing a build, and only then
    the first write.
    """
    if not skip_checksum:
        verify(image, progress)
    info = inspect_backup(image)
    needed = info.required
    if is_device:
        capacity = target_capacity(target, True)
    elif Path(target).exists():
        capacity = Path(target).stat().st_size
    else:
        capacity = None                       # made, at the size it needs
    if needed and capacity is not None and capacity < needed:
        raise RuntimeError(
            f"{target} is {human_size(capacity)}, smaller than the "
            f"{human_size(needed)} this backup occupies.")
    if is_device:
        if not confirmed:
            raise RuntimeError(f"Writing to {target} erases it, and has not "
                               f"been confirmed.")
        devices.claim_for_writing(target, progress.log)

    source = imgsrc.inspect(image)
    stream, proc = imgsrc.open_stream(source)
    created = not is_device and not Path(target).exists()
    try:
        if created:
            Path(target).parent.mkdir(parents=True, exist_ok=True)
        with open(target, "wb" if created else "r+b") as handle:
            progress.step(f"Writing {target}")
            done = 0
            check = is_device and verify_write
            reference: readback.Reference = []
            offset = 0
            while True:
                progress.check_cancelled()
                block = stream.read(CHUNK)
                if not block:
                    break
                write_all(handle, block)
                if check:
                    #  CHUNK is a whole number of read-back blocks.
                    for start in range(0, len(block), readback.BLOCK):
                        part = block[start:start + readback.BLOCK]
                        reference.append((offset + start, len(part),
                                          readback.block_digest(part)))
                offset += len(block)
                done += len(block)
                if needed:
                    progress.fraction(done / needed)
            handle.flush()
            os.fsync(handle.fileno())
        if proc is not None and proc.wait() != 0:
            raise RuntimeError("The decompressor failed; the backup is "
                               "damaged.")
    except BaseException:
        if created:
            Path(target).unlink(missing_ok=True)
        raise
    finally:
        stream.close()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
    if check:
        subprocess.run(["sync"], check=False)
        readback.verify(target, reference, progress)
    elif is_device:
        progress.log("The card was not read back to check it: the check is "
                     "switched off.")
    progress.fraction(1.0)
    progress.step("Done")
    progress.log(f"{human_size(done)} written to {target}")


__all__ = ["backup", "restore", "used_extent", "verify", "ChecksumError",
           "Cancelled"]
