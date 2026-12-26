"""Reading a card back after it is written, to prove it holds what was sent.

A card that reports more space than it has, one that is wearing out, and a
reader that drops bits all accept a write and say nothing. The only test is
to read the data again and compare it with what was written.

A reference is a list of ``(offset, length, sha256)`` entries, one per block
of up to ``BLOCK`` bytes. It comes from one of three places:

* ``copy_and_hash`` copies a stream and hashes it on the way, for the
  routes that write one contiguous run from the start of the card.
* ``TrackedHandle`` records every byte range a build writes through its
  handle and repeats each write at the same offset in a sparse shadow file.
  ``reference`` hashes the written ranges from the shadow once all writing
  is done, so later patches over earlier writes are accounted for. The
  reference never comes from the device: by then the written pages have left
  the page cache, and reading them back would compare the card with itself.

``verify`` then reads the same ranges from the device and compares. Given a
reader over the shadow, it names the first wrong byte.

The read has to reach the card. After ``fsync`` the written pages are clean
but still cached, so a plain read would be answered from memory. ``verify``
asks the kernel to flush the block device's cache (``BLKFLSBUF``, which needs
privilege and is skipped without it) and, for every block, to drop that
block's cached pages (``posix_fadvise`` with ``DONTNEED``, which any user
with read access may do) just before reading it. ``O_DIRECT`` would need
aligned buffers and offsets, which an arbitrary written range does not have.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
from typing import Callable

from .util import MIB, Progress, human_size, write_all

BLOCK = MIB
#  Ranges closer than this are read as one: the bytes between them are read
#  the same way both times, and a few thousand tiny ranges cost more in seeks.
GAP = 64 * 1024
BLKFLSBUF = 0x1261

Reference = list[tuple[int, int, str]]


class ReadBackError(RuntimeError):
    """The card does not hold what was written to it."""


def block_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def copy_and_hash(src, dst, total: int | None, progress: Progress) -> Reference:
    """Copy ``src`` to ``dst`` from offset 0 and return the blocks' digests."""
    reference: Reference = []
    offset = 0
    while True:
        progress.check_cancelled()
        block = src.read(BLOCK)
        if not block:
            break
        write_all(dst, block)
        reference.append((offset, len(block), block_digest(block)))
        offset += len(block)
        if total:
            progress.fraction(offset / total)
    return reference


class Extents:
    """A set of byte ranges, kept as sorted, non-overlapping runs."""

    def __init__(self, gap: int = GAP) -> None:
        self._gap = gap
        self._runs: list[tuple[int, int]] = []
        self._pending: list[tuple[int, int]] = []

    def add(self, start: int, end: int) -> None:
        if end <= start:
            return
        pending = self._pending
        if pending and pending[-1][0] <= start <= pending[-1][1]:
            pending[-1] = (pending[-1][0], max(end, pending[-1][1]))
        else:
            pending.append((start, end))
        if len(pending) > 50_000:
            self._merge()

    def _merge(self) -> None:
        runs = sorted(self._runs + self._pending)
        self._pending = []
        merged: list[tuple[int, int]] = []
        for start, end in runs:
            if merged and start - merged[-1][1] <= self._gap:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        self._runs = merged

    def runs(self) -> list[tuple[int, int]]:
        self._merge()
        return list(self._runs)


class TrackedHandle:
    """A writable file that notes which bytes have been written to it.

    Every write is also made at the same offset in a sparse shadow file, so
    the shadow holds the final intended content of each range written, later
    patches included. ``reference`` hashes the shadow and never the device.
    If the shadow cannot be written it is dropped, ``shadow_error`` says why,
    and the build carries on without a read-back.
    """

    def __init__(self, handle, shadow_dir: str | os.PathLike | None = None
                 ) -> None:
        self._handle = handle
        #  Touching ranges are joined, but a gap is not: the shadow holds
        #  nothing between two writes, while the card may.
        self.written = Extents(gap=0)
        self.shadow_error: str | None = None
        self._fd = -1
        self._path: str | None = None
        try:
            fd, path = tempfile.mkstemp(prefix="readback-", suffix=".shadow",
                                        dir=shadow_dir)
        except OSError as error:
            self.shadow_error = error.strerror or str(error)
        else:
            self._fd, self._path = fd, path

    def write(self, data) -> int:
        start = self._handle.tell()
        count = self._handle.write(data)
        length = memoryview(data).nbytes if count is None else count
        self.written.add(start, start + length)
        self._shadow(start, data, length)
        return count

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def truncate(self, *_args):
        raise RuntimeError("a card is not resized while it is read back")

    def _shadow(self, start: int, data, length: int) -> None:
        if self._fd < 0:
            return
        try:
            view = memoryview(data).cast("B")[:length]
            done = 0
            while done < length:
                done += os.pwrite(self._fd, view[done:], start + done)
        except OSError as error:
            self.shadow_error = error.strerror or str(error)
            self.discard()

    @property
    def shadowed(self) -> bool:
        return self._fd >= 0

    def discard(self) -> None:
        """Close and delete the shadow file; safe to call again."""
        fd, path = self._fd, self._path
        self._fd, self._path = -1, None
        if fd >= 0:
            os.close(fd)
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def shadow_reader(self, offset: int, length: int) -> bytes:
        return _pread_all(self._fd, offset, length)

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.discard()
        return self._handle.__exit__(*exc)

    def reference(self, progress: Progress) -> Reference:
        """Digest what was written, in every range written.

        The bytes come from the shadow file, so they are what the program
        sent however the writes overlapped and whatever the card did with
        them; ``verify`` then asks the card.
        """
        self._handle.flush()
        out: Reference = []
        runs = self.written.runs()
        total = sum(end - start for start, end in runs) or 1
        done = 0
        for start, end in runs:
            offset = start
            while offset < end:
                progress.check_cancelled()
                length = min(BLOCK, end - offset)
                data = _pread_all(self._fd, offset, length)
                out.append((offset, len(data), block_digest(data)))
                offset += length
                done += length
                progress.fraction(done / total)
        return out


def _pread_all(fd: int, offset: int, length: int) -> bytes:
    out = bytearray()
    while len(out) < length:
        data = os.pread(fd, length - len(out), offset + len(out))
        if not data:
            break
        out += data
    return bytes(out)


def flush_device_cache(fd: int) -> None:
    """Drop the block device's cache where the caller is allowed to."""
    try:
        fcntl.ioctl(fd, BLKFLSBUF, 0)
    except OSError:
        pass


def _uncached_read(fd: int, offset: int, length: int) -> bytes:
    os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
    return _pread_all(fd, offset, length)


FAILURE = (
    "The card does not hold what was written to it. The first difference is "
    "at byte {offset:,} ({where}) of {path}. That usually means a fake card "
    "(it claims more space than it has and loses what is written past that "
    "point), a failing card, or a faulty card reader. Do not trust this card;"
    " try another reader first, then another card.")


def verify(path: str, reference: Reference, progress: Progress,
           reader: Callable[[int, int], bytes] | None = None) -> None:
    """Read ``reference``'s ranges back from ``path`` and compare.

    ``reader`` gives the bytes that were written, to name the first wrong
    byte instead of the first wrong block.
    """
    total = sum(length for _o, length, _d in reference) or 1
    progress.step(f"Reading {path} back to check it")
    progress.fraction(0.0)
    fd = os.open(path, os.O_RDONLY)
    try:
        flush_device_cache(fd)
        done = 0
        for offset, length, digest in reference:
            progress.check_cancelled()
            data = _uncached_read(fd, offset, length)
            if block_digest(data) != digest:
                bad = offset
                if reader is not None:
                    want = reader(offset, length)
                    bad += next((i for i, (a, b) in enumerate(zip(data, want))
                                 if a != b), min(len(data), len(want)))
                where = (f"within the block from byte {offset:,}"
                         if reader is None else
                         f"{human_size(bad)} into the card")
                raise ReadBackError(FAILURE.format(
                    offset=bad, where=where, path=path))
            done += length
            progress.fraction(done / total)
    finally:
        os.close(fd)
    progress.fraction(1.0)
    progress.log(f"Read back {human_size(total)} from {path}: it matches "
                 f"what was written.")
