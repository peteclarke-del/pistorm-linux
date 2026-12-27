"""A write-ahead journal for changes made to a card in place.

Before the first write to any 512-byte block that held something at the
start, the block's original bytes are saved to a file on the host and synced.
If the change fails or is cancelled, :meth:`Journal.revert` puts them back and
the card is as it was.  Blocks that were free at the start are not saved: put
back or not, nothing refers to them.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

BLOCK = 512
_RECORD = struct.Struct(">Q")


class Journal:
    """A file-like wrapper that journals writes before passing them on."""

    def __init__(self, handle, path: str | Path,
                 bounds: tuple[int, int] | None = None):
        self._handle = handle
        self.path = Path(path)
        self._file = open(self.path, "wb")        # a failure here refuses
        self._seen: set[int] = set()
        self.bounds = bounds                      # blocks outside are not saved
        self.skip = None                          # offset -> was free at start
        self.records = 0

    # ------------------------------------------------------------- the handle

    def write(self, data) -> int:
        at = self._handle.tell()
        size = len(data)
        if size:
            fresh = [off for off in range(at - at % BLOCK, at + size, BLOCK)
                     if off not in self._seen
                     and not (self.skip and self.skip(off))]
            if fresh:
                self._save(fresh)
                self._handle.seek(at)
        return self._handle.write(data)

    def _save(self, offsets: list[int]) -> None:
        for off in offsets:
            if self.bounds and not self.bounds[0] <= off < self.bounds[1]:
                continue            # the write is refused, so nothing changes
            self._handle.seek(off)
            original = self._handle.read(BLOCK)
            self._file.write(_RECORD.pack(off) + original.ljust(BLOCK, b"\0"))
            self._seen.add(off)
            self.records += 1
        self._file.flush()
        os.fsync(self._file.fileno())

    def truncate(self, *_args) -> None:
        raise RuntimeError("refused to resize the card while changing software")

    def __getattr__(self, name):
        return getattr(self._handle, name)

    # ----------------------------------------------------------------- undo

    def revert(self) -> int:
        """Put every saved block back.  Returns how many."""
        self._file.flush()
        count = 0
        with open(self.path, "rb") as saved:
            while True:
                head = saved.read(_RECORD.size)
                if len(head) < _RECORD.size:
                    break
                body = saved.read(BLOCK)
                if len(body) < BLOCK:
                    break
                self._handle.seek(_RECORD.unpack(head)[0])
                self._handle.write(body)
                count += 1
        self._handle.flush()
        return count

    def discard(self) -> None:
        try:
            self._file.close()
        finally:
            self.path.unlink(missing_ok=True)
