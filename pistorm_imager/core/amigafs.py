"""Reading and writing Amiga OFS/FFS volumes.

The same on-disk format covers a floppy image (an ``.adf``) and a hard disk
partition, so one implementation serves both: we read Workbench files out of
ADFs and write them into an FFS partition on the card.

Block layout follows the Amiga Disk Format specification.  Every structure is
big-endian, 512 bytes, and carries a checksum long that must make the block's
longs sum to zero.

Only what an installer needs is implemented: reading whole volumes, and writing
a fresh volume from scratch.  There is no support for deleting or rewriting
files in place, because an install only ever adds.
"""
from __future__ import annotations

import dataclasses
import datetime
import struct
from typing import BinaryIO, Iterator

BLOCK = 512
LONGS = BLOCK // 4          # 128
HT_SIZE = LONGS - 56        # 72 hash table / data pointer entries
MAX_NAME = 30
MAX_COMMENT = 79

# Block primary types
T_HEADER = 2
T_DATA = 8
T_LIST = 16

# Block secondary types
ST_ROOT = 1
ST_USERDIR = 2
ST_FILE = -3
ST_LINKFILE = -4
ST_LINKDIR = 4
ST_SOFTLINK = 3

# Boot block flags
FLAG_FFS = 1
FLAG_INTL = 2
FLAG_DIRCACHE = 4

OFS_DATA_SIZE = BLOCK - 24   # 488 payload bytes per OFS data block

DOSTYPE_BASE = 0x444F5300    # 'DOS\0'


class AmigaFsError(RuntimeError):
    pass


AMIGA_EPOCH = datetime.datetime(1978, 1, 1)
TICKS_PER_SECOND = 50


def amiga_now() -> tuple[int, int, int]:
    """Now, as an AmigaDOS DateStamp: days, minutes and ticks since 1978.

    Local time, because that is what an Amiga keeps.
    """
    since = datetime.datetime.now() - AMIGA_EPOCH
    seconds = since.seconds
    return (since.days, seconds // 60,
            (seconds % 60) * TICKS_PER_SECOND
            + since.microseconds * TICKS_PER_SECOND // 1_000_000)


def stamped(days: int, mins: int, ticks: int) -> tuple[int, int, int]:
    """A date as given, or now when none was.

    A drawer or file this tool makes without a date of its own used to be
    dated the first of January 1978, and AddDataTypes REFRESH looks at a
    drawer's date to see whether there is anything to load: DEVS:DataTypes
    dated day nought was never read, no picture could be loaded, and every
    AmigaOS 3.2 card stopped at boot on "can't load picture". AmigaOS dates
    what it makes with the time it was made, and so does this.
    """
    return (days, mins, ticks) if (days or mins or ticks) else amiga_now()


def dostype_flags(dostype: int) -> int:
    return dostype & 0xFF


def is_dos_family(dostype: int) -> bool:
    """Whether the ROM's own file system handles this, rather than a handler.

    Only the low byte of a dostype carries the OFS/FFS flags, so testing that
    byte alone says nothing about which file system it belongs to: PFS3 is
    'PFS\\3', whose flag byte reads as FFS-with-directory-cache.
    """
    return dostype & 0xFFFFFF00 == DOSTYPE_BASE


def is_ffs(dostype: int) -> bool:
    return bool(dostype_flags(dostype) & FLAG_FFS)


def can_change_in_place(dostype: int) -> bool:
    """A plain DOS FFS volume: no directory cache to keep up to date."""
    return (is_dos_family(dostype) and is_ffs(dostype)
            and not dostype_flags(dostype) & FLAG_DIRCACHE)


def is_intl(dostype: int) -> bool:
    """International mode: also used implicitly by directory-cache volumes."""
    flags = dostype_flags(dostype)
    return bool(flags & FLAG_INTL) or bool(flags & FLAG_DIRCACHE)


def checksum(block: bytes | bytearray, offset: int = 20) -> int:
    """Value for the checksum long so the block's longs sum to zero."""
    total = 0
    for index in range(LONGS):
        if index * 4 == offset:
            continue
        total = (total + struct.unpack_from(">I", block, index * 4)[0]) & 0xFFFFFFFF
    return (-total) & 0xFFFFFFFF


def apply_checksum(block: bytearray, offset: int = 20) -> None:
    struct.pack_into(">I", block, offset, 0)
    struct.pack_into(">I", block, offset, checksum(block, offset))


def verify_checksum(block: bytes, offset: int = 20) -> bool:
    total = 0
    for index in range(LONGS):
        total = (total + struct.unpack_from(">I", block, index * 4)[0]) & 0xFFFFFFFF
    return total == 0


def _upper(code: int, intl: bool) -> int:
    if intl:
        if 97 <= code <= 122 or 224 <= code <= 254 and code != 247:
            return code - 32
        return code
    return code - 32 if 97 <= code <= 122 else code


def hash_name(name: str, intl: bool) -> int:
    """AmigaDOS directory hash. Case- and (in intl mode) accent-insensitive."""
    raw = name.encode("latin-1", errors="replace")
    value = len(raw)
    for byte in raw:
        value = (value * 13 + _upper(byte, intl)) & 0x7FF
    return value % HT_SIZE


def names_equal(left: str, right: str, intl: bool) -> bool:
    if len(left) != len(right):
        return False
    a = left.encode("latin-1", errors="replace")
    b = right.encode("latin-1", errors="replace")
    return all(_upper(x, intl) == _upper(y, intl) for x, y in zip(a, b))


def read_bstr(block: bytes, offset: int, limit: int = MAX_NAME) -> str:
    length = min(block[offset], limit)
    return block[offset + 1:offset + 1 + length].decode("latin-1")


def write_bstr(block: bytearray, offset: int, text: str, limit: int = MAX_NAME) -> None:
    raw = text.encode("latin-1", errors="replace")[:limit]
    block[offset] = len(raw)
    block[offset + 1:offset + 1 + len(raw)] = raw


def root_block_number(total_blocks: int, reserved: int = 2) -> int:
    """Where AmigaDOS puts the root block of a volume of this size."""
    return (total_blocks - 1 + reserved) // 2


@dataclasses.dataclass
class Entry:
    """One directory entry inside an Amiga volume."""

    name: str
    block: int
    is_dir: bool
    size: int = 0
    protect: int = 0
    comment: str = ""
    days: int = 0
    mins: int = 0
    ticks: int = 0

    @property
    def is_file(self) -> bool:
        return not self.is_dir


class Volume:
    """An OFS/FFS volume living inside ``handle`` at ``offset``."""

    def __init__(self, handle: BinaryIO, offset: int = 0,
                 total_blocks: int | None = None, reserved: int = 2):
        self.f = handle
        self.base = offset
        self.reserved = reserved
        if total_blocks is None:
            handle.seek(0, 2)
            total_blocks = (handle.tell() - offset) // BLOCK
        self.total_blocks = total_blocks
        self._read_boot()

    # ------------------------------------------------------------ low level

    def read_block(self, number: int) -> bytes:
        if not 0 <= number < self.total_blocks:
            raise AmigaFsError(f"block {number} is outside the volume")
        self.f.seek(self.base + number * BLOCK)
        data = self.f.read(BLOCK)
        if len(data) != BLOCK:
            raise AmigaFsError(f"short read at block {number}")
        return data

    def write_block(self, number: int, data: bytes) -> None:
        if len(data) != BLOCK:
            raise AmigaFsError("blocks must be exactly 512 bytes")
        if not 0 <= number < self.total_blocks:
            raise AmigaFsError(f"block {number} is outside the volume")
        self.f.seek(self.base + number * BLOCK)
        self.f.write(data)

    def _read_boot(self) -> None:
        boot = self.read_block(0)
        if boot[0:3] != b"DOS":
            raise AmigaFsError("not an Amiga file system (no 'DOS' signature)")
        self.dostype = struct.unpack_from(">I", boot, 0)[0]
        self.ffs = is_ffs(self.dostype)
        self.intl = is_intl(self.dostype)
        self.root = root_block_number(self.total_blocks, self.reserved)

    # -------------------------------------------------------------- reading

    @property
    def name(self) -> str:
        return read_bstr(self.read_block(self.root), 432)

    def _hash_table(self, block_number: int) -> list[int]:
        block = self.read_block(block_number)
        return list(struct.unpack_from(f">{HT_SIZE}I", block, 24))

    def _entry_from_block(self, number: int) -> Entry | None:
        block = self.read_block(number)
        if struct.unpack_from(">I", block, 0)[0] != T_HEADER:
            return None
        sec_type = struct.unpack_from(">i", block, 508)[0]
        if sec_type not in (ST_USERDIR, ST_FILE, ST_LINKDIR, ST_LINKFILE, ST_SOFTLINK):
            return None
        return Entry(
            name=read_bstr(block, 432),
            block=number,
            is_dir=sec_type in (ST_USERDIR, ST_LINKDIR),
            size=struct.unpack_from(">I", block, 324)[0] if sec_type == ST_FILE else 0,
            protect=struct.unpack_from(">I", block, 320)[0],
            comment=read_bstr(block, 328, MAX_COMMENT),
            days=struct.unpack_from(">I", block, 420)[0],
            mins=struct.unpack_from(">I", block, 424)[0],
            ticks=struct.unpack_from(">I", block, 428)[0],
        )

    def listdir(self, block_number: int | None = None) -> list[Entry]:
        """Entries of a directory, following every hash chain."""
        block_number = self.root if block_number is None else block_number
        entries: list[Entry] = []
        seen: set[int] = set()
        for head in self._hash_table(block_number):
            current = head
            while current:
                if current in seen:
                    break                      # damaged image: stop, don't loop
                seen.add(current)
                entry = self._entry_from_block(current)
                if entry is None:
                    break
                entries.append(entry)
                current = struct.unpack_from(">I", self.read_block(current), 496)[0]
        return sorted(entries, key=lambda e: e.name.lower())

    def walk(self, block_number: int | None = None,
             path: str = "") -> Iterator[tuple[str, Entry]]:
        """Yield ``(path, entry)`` for everything under a directory."""
        for entry in self.listdir(block_number):
            full = f"{path}/{entry.name}" if path else entry.name
            yield full, entry
            if entry.is_dir:
                yield from self.walk(entry.block, full)

    def read_file(self, entry: Entry | int) -> bytes:
        """Read a file's contents, following its extension block chain."""
        block_number = entry.block if isinstance(entry, Entry) else entry
        header = self.read_block(block_number)
        size = struct.unpack_from(">I", header, 324)[0]
        out = bytearray()
        current = block_number
        while current:
            block = self.read_block(current)
            high_seq = struct.unpack_from(">I", block, 8)[0]
            pointers = struct.unpack_from(f">{HT_SIZE}I", block, 24)
            #  Data pointers are stored in reverse order.
            for index in range(high_seq):
                data_block = pointers[HT_SIZE - 1 - index]
                if not data_block:
                    continue
                raw = self.read_block(data_block)
                if self.ffs:
                    out += raw
                else:
                    used = struct.unpack_from(">I", raw, 12)[0]
                    out += raw[24:24 + min(used, OFS_DATA_SIZE)]
                if len(out) >= size:
                    break
            current = struct.unpack_from(">I", block, 504)[0]  # extension block
            if len(out) >= size:
                break
        if len(out) < size:
            raise AmigaFsError(
                f"file is truncated: expected {size} bytes, recovered {len(out)}")
        return bytes(out[:size])

    def find(self, path: str) -> Entry | None:
        """Look up a path such as ``Libs/workbench.library``."""
        current = self.root
        entry: Entry | None = None
        for part in [p for p in path.replace("\\", "/").split("/") if p]:
            entry = next((e for e in self.listdir(current)
                          if names_equal(e.name, part, self.intl)), None)
            if entry is None:
                return None
            current = entry.block
        return entry

    def describe(self) -> str:
        kind = "FFS" if self.ffs else "OFS"
        if self.intl:
            kind += "-INTL"
        return (f'"{self.name}" ({kind}, {self.total_blocks} blocks, '
                f'root at {self.root})')


# ---------------------------------------------------------------- writing

DOSTYPE_OFS = 0x444F5300
DOSTYPE_FFS = 0x444F5301
DOSTYPE_OFS_INTL = 0x444F5302
DOSTYPE_FFS_INTL = 0x444F5303

BITMAP_LONGS = LONGS - 1          # a bitmap block holds 127 longs of bits
BITS_PER_BITMAP = BITMAP_LONGS * 32   # 4064 blocks described per bitmap block
ROOT_BM_PAGES = 25                # bitmap pointers that fit in the root block
BM_EXT_POINTERS = LONGS - 1       # pointers in a bitmap extension block

#  FFS with 512-byte blocks is fine well past this, but AmigaOS 3.1's own
#  file system starts misbehaving on very large volumes, and a Workbench
#  partition never needs to be huge.
FFS_SAFE_LIMIT = 4 * 1024 * 1024 * 1024


class VolumeWriter(Volume):
    """Creates and populates an OFS/FFS volume.

    The bitmap is held in memory (one byte per block) while writing and packed
    out at :meth:`close`, which keeps allocation simple and avoids rewriting
    bitmap blocks for every data block.
    """

    def __init__(self, handle: BinaryIO, offset: int, total_blocks: int,
                 reserved: int = 2, *, _skip_boot: bool = False):
        self.f = handle
        self.base = offset
        self.reserved = reserved
        self.total_blocks = total_blocks
        if not _skip_boot:
            self._read_boot()
        self._free = bytearray()
        self._rover = 0
        self._bitmap_blocks: list[int] = []
        self._bitmap_ext_blocks: list[int] = []

    # -------------------------------------------------------- construction

    @classmethod
    def format(cls, handle: BinaryIO, offset: int, total_blocks: int, name: str,
               dostype: int = DOSTYPE_FFS_INTL, reserved: int = 2,
               *, bootable: bool = False) -> "VolumeWriter":
        """Lay down a brand new, empty volume."""
        if total_blocks < 32:
            raise AmigaFsError("volume is too small to hold a file system")
        if not is_ffs(dostype):
            raise AmigaFsError(
                "only FFS volumes can be created; OFS is read-only here")
        volume = cls(handle, offset, total_blocks, reserved, _skip_boot=True)
        volume.dostype = dostype
        volume.ffs = is_ffs(dostype)
        volume.intl = is_intl(dostype)
        volume.root = root_block_number(total_blocks, reserved)

        #  Everything free to begin with, then reserve the fixed structures.
        volume._free = bytearray(b"\1" * total_blocks)
        for block in range(reserved):
            volume._free[block] = 0
        volume._free[volume.root] = 0

        bits = total_blocks - reserved
        count = -(-bits // BITS_PER_BITMAP)
        extra = max(0, count - ROOT_BM_PAGES)
        ext_count = -(-extra // BM_EXT_POINTERS) if extra else 0
        #  Bitmap blocks sit immediately after the root block, as AmigaDOS does.
        cursor = volume.root + 1
        for _ in range(count):
            volume._bitmap_blocks.append(cursor)
            volume._free[cursor] = 0
            cursor += 1
        for _ in range(ext_count):
            volume._bitmap_ext_blocks.append(cursor)
            volume._free[cursor] = 0
            cursor += 1
        volume._rover = cursor

        #  Boot block: the DOS type, and optionally room for boot code.
        boot = bytearray(reserved * BLOCK)
        struct.pack_into(">I", boot, 0, dostype)
        handle.seek(offset)
        handle.write(bytes(boot))

        #  An empty root block.
        root = bytearray(BLOCK)
        struct.pack_into(">IIII", root, 0, T_HEADER, 0, 0, HT_SIZE)
        struct.pack_into(">i", root, 312, -1)          # bitmap is valid
        write_bstr(root, 432, name)
        struct.pack_into(">i", root, 508, ST_ROOT)
        volume.write_block(volume.root, bytes(root))
        volume._write_bitmap_pointers()
        volume.touch_root()
        return volume

    # ---------------------------------------------------------- allocation

    def allocate(self, count: int = 1) -> list[int]:
        """Reserve ``count`` blocks, preferring a contiguous run."""
        out: list[int] = []
        scanned = 0
        block = self._rover
        while len(out) < count:
            if scanned > self.total_blocks:
                for number in out:
                    self._free[number] = 1
                raise AmigaFsError("the Amiga partition is full")
            if block >= self.total_blocks:
                block = self.reserved
                scanned += 1
                continue
            if self._free[block]:
                self._free[block] = 0
                out.append(block)
            block += 1
            scanned += 1
        self._rover = block
        return out

    @property
    def free_blocks(self) -> int:
        return sum(self._free)

    @property
    def free_bytes(self) -> int:
        return self.free_blocks * BLOCK

    @property
    def max_name_length(self) -> int:
        """FFS has a hard 30-character limit; PFS3 does not."""
        return MAX_NAME

    def _write_bitmap_pointers(self) -> None:
        root = bytearray(self.read_block(self.root))
        in_root = self._bitmap_blocks[:ROOT_BM_PAGES]
        for index in range(ROOT_BM_PAGES):
            value = in_root[index] if index < len(in_root) else 0
            struct.pack_into(">I", root, 316 + index * 4, value)
        struct.pack_into(">I", root, 416,
                         self._bitmap_ext_blocks[0] if self._bitmap_ext_blocks else 0)
        apply_checksum(root)
        self.write_block(self.root, bytes(root))

        remaining = self._bitmap_blocks[ROOT_BM_PAGES:]
        for position, ext_block in enumerate(self._bitmap_ext_blocks):
            chunk = remaining[position * BM_EXT_POINTERS:
                              (position + 1) * BM_EXT_POINTERS]
            block = bytearray(BLOCK)
            for index, pointer in enumerate(chunk):
                struct.pack_into(">I", block, index * 4, pointer)
            nxt = (self._bitmap_ext_blocks[position + 1]
                   if position + 1 < len(self._bitmap_ext_blocks) else 0)
            struct.pack_into(">I", block, BLOCK - 4, nxt)
            self.write_block(ext_block, bytes(block))

    def flush_bitmap(self) -> None:
        """Pack the in-memory free map into the volume's bitmap blocks."""
        for index, block_number in enumerate(self._bitmap_blocks):
            block = bytearray(BLOCK)
            first_bit = index * BITS_PER_BITMAP
            for long_index in range(BITMAP_LONGS):
                value = 0
                base = first_bit + long_index * 32
                for bit in range(32):
                    block_id = self.reserved + base + bit
                    if block_id < self.total_blocks and self._free[block_id]:
                        value |= 1 << bit
                struct.pack_into(">I", block, 4 + long_index * 4, value)
            apply_checksum(block, offset=0)
            self.write_block(block_number, bytes(block))

    # ------------------------------------------------------- entry writing

    def touch_root(self, days: int = 0, mins: int = 0, ticks: int = 0,
                   created: bool = True) -> None:
        """Stamp the root block.  ``created=False`` leaves the volume's
        creation date alone: the Amiga identifies a disk by it."""
        root = bytearray(self.read_block(self.root))
        for offset in (420, 472, 484) if created else (420, 472):
            struct.pack_into(">III", root, offset, days, mins, ticks)
        apply_checksum(root)
        self.write_block(self.root, bytes(root))

    def _link_into_directory(self, parent: int, name: str, child: int) -> None:
        """Add ``child`` to ``parent``'s hash table, at the head of its chain."""
        slot = hash_name(name, self.intl)
        parent_block = bytearray(self.read_block(parent))
        head = struct.unpack_from(">I", parent_block, 24 + slot * 4)[0]

        child_block = bytearray(self.read_block(child))
        struct.pack_into(">I", child_block, 496, head)      # hash_chain
        struct.pack_into(">I", child_block, 500, parent)    # parent
        apply_checksum(child_block)
        self.write_block(child, bytes(child_block))

        struct.pack_into(">I", parent_block, 24 + slot * 4, child)
        apply_checksum(parent_block)
        self.write_block(parent, bytes(parent_block))

    def _entry_exists(self, parent: int, name: str) -> Entry | None:
        return next((e for e in self.listdir(parent)
                     if names_equal(e.name, name, self.intl)), None)

    def mkdir(self, parent: int, name: str, *, protect: int = 0,
              comment: str = "", days: int = 0, mins: int = 0,
              ticks: int = 0, check_existing: bool = True) -> int:
        existing = self._entry_exists(parent, name) if check_existing else None
        if existing is not None:
            if not existing.is_dir:
                raise AmigaFsError(f"{name} already exists as a file")
            return existing.block
        days, mins, ticks = stamped(days, mins, ticks)
        block_number = self.allocate()[0]
        block = bytearray(BLOCK)
        struct.pack_into(">II", block, 0, T_HEADER, block_number)
        struct.pack_into(">I", block, 320, protect)
        write_bstr(block, 328, comment, MAX_COMMENT)
        struct.pack_into(">III", block, 420, days, mins, ticks)
        write_bstr(block, 432, name)
        struct.pack_into(">i", block, 508, ST_USERDIR)
        apply_checksum(block)
        self.write_block(block_number, bytes(block))
        self._link_into_directory(parent, name, block_number)
        return block_number

    def makedirs(self, path: str, parent: int | None = None) -> int:
        current = self.root if parent is None else parent
        for part in [p for p in path.replace("\\", "/").split("/") if p]:
            current = self.mkdir(current, part)
        return current

    def write_file(self, parent: int, name: str, data: bytes, *,
                   protect: int = 0, comment: str = "", days: int = 0,
                   mins: int = 0, ticks: int = 0,
                   check_existing: bool = True) -> int:
        """Write a file into ``parent``. FFS data blocks are raw 512-byte blocks.

        ``check_existing`` costs a full directory walk, which is O(n) per file
        and so O(n^2) over a directory.  Filling a fresh volume, where nothing
        can already be there, should pass ``False``.
        """
        if not self.ffs:
            raise AmigaFsError("writing to an OFS volume is not supported")
        if check_existing and self._entry_exists(parent, name) is not None:
            raise AmigaFsError(f"{name} already exists")

        chunks = [data[i:i + BLOCK] for i in range(0, len(data), BLOCK)] or []
        #  All blocks are claimed before any is written; a refusal returns
        #  every claim so the free map stays truthful.
        claimed: list[int] = []
        try:
            header_number = self.allocate()[0]
            claimed.append(header_number)
            data_blocks = self.allocate(len(chunks)) if chunks else []
            claimed += data_blocks
            ext_count = max(0, -(-len(data_blocks) // HT_SIZE) - 1)
            ext_numbers = self.allocate(ext_count) if ext_count else []
        except AmigaFsError:
            for number in claimed:
                self._free[number] = 1
            raise
        for number, chunk in zip(data_blocks, chunks):
            self.write_block(number, chunk.ljust(BLOCK, b"\0"))

        #  The header holds the first 72 pointers; the rest go in a chain of
        #  extension blocks, all storing their pointers in reverse order.
        groups = [data_blocks[i:i + HT_SIZE]
                  for i in range(0, len(data_blocks), HT_SIZE)] or [[]]

        header = bytearray(BLOCK)
        struct.pack_into(">IIII", header, 0, T_HEADER, header_number,
                         len(groups[0]), 0)
        struct.pack_into(">I", header, 16, data_blocks[0] if data_blocks else 0)
        for index, block_number in enumerate(groups[0]):
            struct.pack_into(">I", header, 24 + (HT_SIZE - 1 - index) * 4, block_number)
        struct.pack_into(">I", header, 320, protect)
        struct.pack_into(">I", header, 324, len(data))
        write_bstr(header, 328, comment, MAX_COMMENT)
        struct.pack_into(">III", header, 420, *stamped(days, mins, ticks))
        write_bstr(header, 432, name)
        struct.pack_into(">I", header, 504, ext_numbers[0] if ext_numbers else 0)
        struct.pack_into(">i", header, 508, ST_FILE)
        apply_checksum(header)
        self.write_block(header_number, bytes(header))

        for position, ext_number in enumerate(ext_numbers):
            group = groups[position + 1]
            block = bytearray(BLOCK)
            struct.pack_into(">III", block, 0, T_LIST, ext_number, len(group))
            for index, block_number in enumerate(group):
                struct.pack_into(">I", block, 24 + (HT_SIZE - 1 - index) * 4,
                                 block_number)
            struct.pack_into(">I", block, 500, header_number)
            nxt = ext_numbers[position + 1] if position + 1 < len(ext_numbers) else 0
            struct.pack_into(">I", block, 504, nxt)
            struct.pack_into(">i", block, 508, ST_FILE)
            apply_checksum(block)
            self.write_block(ext_number, bytes(block))

        self._link_into_directory(parent, name, header_number)
        return header_number

    def close(self) -> None:
        self.flush_bitmap()
        self.f.flush()


class ExistingWriter(VolumeWriter):
    """Changes a finished FFS volume in place, one file at a time.

    The free map is read from the volume's bitmap blocks.  The bitmap is
    flagged invalid before the first change and valid again at :meth:`close`,
    so a write cut short leaves a disk that AmigaOS validates instead of one
    whose bitmap it trusts.
    """

    def __init__(self, handle: BinaryIO, offset: int, total_blocks: int,
                 reserved: int = 2):
        super().__init__(handle, offset, total_blocks, reserved)
        if not is_dos_family(self.dostype) or not self.ffs \
                or dostype_flags(self.dostype) & FLAG_DIRCACHE:
            raise AmigaFsError("only plain FFS volumes can be changed in "
                               "place")
        self._dirty = False
        self._load_bitmap()

    @classmethod
    def open(cls, handle: BinaryIO, offset: int, blocks: int,
             reserved: int = 2) -> "ExistingWriter":
        return cls(handle, offset, blocks, reserved)

    def _load_bitmap(self) -> None:
        root = self.read_block(self.root)
        if not verify_checksum(root):
            raise AmigaFsError("the root block is damaged")
        if struct.unpack_from(">i", root, 508)[0] != ST_ROOT:
            raise AmigaFsError("no root block where one was expected")
        if struct.unpack_from(">i", root, 312)[0] != -1:
            raise AmigaFsError(
                "the disk's bitmap is not marked valid: validate it on the "
                "Amiga first")
        pages = [p for p in struct.unpack_from(f">{ROOT_BM_PAGES}I", root, 316) if p]
        ext = struct.unpack_from(">I", root, 416)[0]
        seen: set[int] = set()
        while ext:
            if ext in seen:
                raise AmigaFsError("the bitmap extension chain loops")
            seen.add(ext)
            self._bitmap_ext_blocks.append(ext)
            block = self.read_block(ext)
            pages += [p for p in struct.unpack_from(f">{BM_EXT_POINTERS}I", block, 0) if p]
            ext = struct.unpack_from(">I", block, BLOCK - 4)[0]
        need = -(-(self.total_blocks - self.reserved) // BITS_PER_BITMAP)
        if len(pages) != need:
            raise AmigaFsError("the bitmap does not cover the whole volume")
        self._bitmap_blocks = pages
        self._free = bytearray(self.total_blocks)
        for index, number in enumerate(pages):
            block = self.read_block(number)
            if not verify_checksum(block, offset=0):
                raise AmigaFsError(f"bitmap block {number} is damaged")
            for long_index in range(BITMAP_LONGS):
                value = struct.unpack_from(">I", block, 4 + long_index * 4)[0]
                if not value:
                    continue
                base = self.reserved + index * BITS_PER_BITMAP + long_index * 32
                for bit in range(32):
                    if value >> bit & 1 and base + bit < self.total_blocks:
                        self._free[base + bit] = 1
        self._rover = self.reserved

    # ------------------------------------------------------------- flagging

    def _set_bitmap_flag(self, valid: bool) -> None:
        root = bytearray(self.read_block(self.root))
        struct.pack_into(">i", root, 312, -1 if valid else 0)
        apply_checksum(root)
        self.write_block(self.root, bytes(root))

    def _begin(self) -> None:
        if not self._dirty:
            self._set_bitmap_flag(False)
            self._dirty = True

    def allocate(self, count: int = 1) -> list[int]:
        self._begin()
        return super().allocate(count)

    # -------------------------------------------------------------- removal

    def _unlink(self, parent: int, entry_block: int) -> None:
        """Take ``entry_block`` out of ``parent``'s hash chain."""
        header = self.read_block(entry_block)
        name = read_bstr(header, 432)
        after = struct.unpack_from(">I", header, 496)[0]
        slot = hash_name(name, self.intl)
        block = bytearray(self.read_block(parent))
        current = struct.unpack_from(">I", block, 24 + slot * 4)[0]
        if current == entry_block:
            struct.pack_into(">I", block, 24 + slot * 4, after)
            apply_checksum(block)
            self.write_block(parent, bytes(block))
            return
        hops = 0
        while current and hops <= self.total_blocks:
            previous = bytearray(self.read_block(current))
            nxt = struct.unpack_from(">I", previous, 496)[0]
            if nxt == entry_block:
                struct.pack_into(">I", previous, 496, after)
                apply_checksum(previous)
                self.write_block(current, bytes(previous))
                return
            current = nxt
            hops += 1
        raise AmigaFsError(f"{name} is not in its directory's hash chain")

    def _file_blocks(self, header_block: int) -> list[int]:
        """Every block a file occupies: header, extensions and data."""
        owned = [header_block]
        current = header_block
        seen = {header_block}
        while current:
            block = self.read_block(current)
            count = struct.unpack_from(">I", block, 8)[0]
            if count > HT_SIZE:
                raise AmigaFsError(f"file block {current} is damaged")
            pointers = struct.unpack_from(f">{HT_SIZE}I", block, 24)
            owned += [pointers[HT_SIZE - 1 - i] for i in range(count)]
            current = struct.unpack_from(">I", block, 504)[0]
            if current:
                if current in seen:
                    raise AmigaFsError("a file's extension chain loops")
                seen.add(current)
                owned.append(current)
        for number in owned:
            if not self.reserved <= number < self.total_blocks:
                raise AmigaFsError(f"file points outside the volume ({number})")
        return owned

    def delete(self, parent: int, name: str) -> None:
        """Remove a file or an empty drawer."""
        entry = self._entry_exists(parent, name)
        if entry is None:
            raise AmigaFsError(f"{name} does not exist")
        if entry.is_dir:
            if self.listdir(entry.block):
                raise AmigaFsError(f"{name} is not empty")
            owned = [entry.block]
        else:
            sec = struct.unpack_from(">i", self.read_block(entry.block), 508)[0]
            if sec != ST_FILE:
                raise AmigaFsError(f"{name} is a link; links are not removed")
            owned = self._file_blocks(entry.block)
        self._begin()
        self._unlink(parent, entry.block)
        for number in owned:
            self._free[number] = 1

    def replace_file(self, parent: int, name: str, data: bytes, **attrs) -> int:
        """Write ``data`` as ``name``, then retire the file it replaces."""
        old = self._entry_exists(parent, name)
        if old is not None and old.is_dir:
            raise AmigaFsError(f"{name} is a drawer")
        if old is not None:
            attrs.setdefault("protect", old.protect)
        new = self.write_file(parent, name, data, check_existing=False, **attrs)
        if old is not None:
            owned = self._file_blocks(old.block)
            self._unlink(parent, old.block)
            for number in owned:
                self._free[number] = 1
        return new

    def close(self) -> None:
        if self._dirty:
            self.flush_bitmap()
            self.touch_root(*amiga_now(), created=False)
            self._set_bitmap_flag(True)
            self._dirty = False
        self.f.flush()
