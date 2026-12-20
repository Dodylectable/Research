# ==========================================================================================
#   SPIDER-MAN: THE MOVIE (XBOX) XBS TOOL
#       Extracts, unpacks and repacks the original Xbox game's archives (`*.XBS`).
#
#       Usage: Drag and drop one or more .xbs files on top of this script to extract each
#       one into "<name>_extracted" next to it, or use a command:
#           info        ARCHIVE             Header summary and integrity checks
#           list        ARCHIVE             File names, types and sizes
#           extract     ARCHIVE OUT_DIR     Extract with the real names (+ manifest.json)
#           decompress  ARCHIVE OUT.xbs     Write an uncompressed XBS (For 010 Editor)
#           compress    ARCHIVE OUT.xbs     Write a game-format (ZLib) XBS
#           selftest    ARCHIVE             Decompress -> compress round trip, byte compare
#       Every command takes either a compressed (game) or an uncompressed XBS.
#
#       Game files store each pool and the TOC as a ZLib stream (level 1, "78 01") with flags 0.
#       Uncompressed files are made by this tool: same layout with raw bytes, the stored sizes
#       equal the real ones and the flags are "DCMP". The game doesn't know them.
#
#       Author: Dodylectable
# ==========================================================================================

import argparse, json, struct, sys, zlib
from collections import Counter
from pathlib import Path

XBS_MAGIC    = 0x00055AFE
XBS_RAW_FLAG = 0x504D4344
"""DCMP: Marks the uncompressed files this tool writes."""

HEADER_SIZE    = 64
TOC_ENTRY_SIZE = 64
FOOTER_SIZE    = 32
STREAM_ALIGN   = 32

ZLIB_LEVEL = 1
"""Reproduces the shipped streams byte for byte."""

MAX_POOL_SIZE   = 512 << 20
MAX_ENTRY_COUNT = 0x100000
"""Sanity caps (The Xbox had 64 MB)."""

NAME_CHARSET = (
    "?123456789"                 # 0-9   (0 is unused, maybe a terminator)
    "0?_???"                     # 10-15 ("0" is 10, "_" is 12)
    "abcdefghijklmnopqrstuvwxyz" # 16-41
    + "?" * 18                   # 42-59
    + ".???"                     # 60-63
)
"""The 6-bit characters of the packed names. "?" is a code that never shows up in the shipped files."""

NAME_CODES     = {character: code for code, character in enumerate(NAME_CHARSET) if character != "?"}
NAME_WORDS     = 4
CHARS_PER_WORD = 10
MAX_NAME_SIZE  = NAME_WORDS * CHARS_PER_WORD

TYPE_NAMES = {
    1:  "text",   # Text pool: .ent .enx .tbb .ai .fon .scn .sx .terx, etc.
    3:  "anml",   # ANMX animation
    5:  "snml",   # SNMX scene animation set (Named ANMX tracks)
    6:  "ifl",    # Image file list (Texture flipbook)
    7:  "xbmesh", # XBXM mesh
    8:  "dds",    # DDS texture
    9:  "sxl",    # Compiled script bytecode
    16: "coll",   # COLL collision
}

POOL_NAMES = {0: "text", 1: "binary"}

# =============
# READER CLASS
# =============

class Reader():
    """The parts of the add-ons' Reader this tool needs, with the same names."""
    def __init__(self, buf: bytes, is_little_endian: bool = True):
        self.data: bytes = buf
        self.offset: int = 0
        self.LE: bool = is_little_endian

    def read(self, fmt: str) -> tuple:
        fmt = ("<" if self.LE else ">") + fmt
        result = struct.unpack_from(fmt, self.data, self.offset)
        self.offset += struct.calcsize(fmt)
        return result

    def read_raw(self, length: int) -> bytes: return self.read(f"{length}s")[0]
    def ubyte(self) -> int: return self.read("B")[0]
    def ushort(self) -> int: return self.read("H")[0]
    def uint32(self) -> int: return self.read("I")[0]

def align_up(value: int, alignment: int = STREAM_ALIGN) -> int: return (value + alignment - 1) // alignment * alignment

# =============
# PACKED NAMES
# =============

def decode_name(data: bytes, strict: bool = True) -> str:
    """Unpack a 32-byte name: four uint64s of up to 10 characters each, 6 bits per character starting at bit 58. The low 4 bits hold the
    word's character count and unused words are 0. `strict` False keeps unknown characters as their code, e.g. "(42)"."""
    characters: list[str] = []
    ended = False
    for index, word in enumerate(Reader(data).read(f"{NAME_WORDS}Q")):
        if word == 0: ended = True; continue
        if ended: raise ValueError(f"name word {index} is non-zero after the name ended")

        count = word & 0xF
        if count == 0 or count > CHARS_PER_WORD: raise ValueError(f"name word {index} has an invalid character count ({count})")
        if count < CHARS_PER_WORD: ended = True # A partial word is always the last one
        if strict and (word >> 4) & ((1 << (60 - 6 * count)) - 1): raise ValueError(f"name word {index} has stray bits below its {count} characters")

        for position in range(count):
            code = (word >> (58 - 6 * position)) & 0x3F
            character = NAME_CHARSET[code]
            if character == "?":
                if strict: raise ValueError(f"name uses the unknown character code {code}")
                character = f"({code})"
            characters.append(character)

    if not characters: raise ValueError("empty name")
    return "".join(characters)

def encode_name(name: str) -> bytes:
    """Pack a name the way decode_name reads it. Names are lowercase only."""
    name = name.lower()
    if not name: raise ValueError("cannot encode an empty name")
    if len(name) > MAX_NAME_SIZE: raise ValueError(f"name '{name}' is longer than {MAX_NAME_SIZE} characters")
    unknown = sorted({character for character in name if character not in NAME_CODES})
    if unknown: raise ValueError(f"name '{name}' has characters the game can't store: {unknown}")

    words = [0] * NAME_WORDS
    for index in range(0, len(name), CHARS_PER_WORD):
        chunk = name[index:index + CHARS_PER_WORD]
        word = len(chunk)
        for position, character in enumerate(chunk): word |= NAME_CODES[character] << (58 - 6 * position)
        words[index // CHARS_PER_WORD] = word
    return struct.pack(f"<{NAME_WORDS}Q", *words)

# ============
# XBS ARCHIVE
# ============

class XBSHeader():
    """The 64-byte header. The members stay in file order and nothing else is stored here: pack() and the manifest go through them."""
    def __init__(self, reader: Reader):
        self.toc_offset:    int = reader.uint32()
        self.magic:         int = reader.uint32()
        self.entry_count:   int = reader.uint32()
        self.bin_offset:    int = reader.uint32()
        self.unk_10:        int = reader.uint32()
        self.bin_size:      int = reader.uint32()
        self.footer_offset: int = reader.uint32()
        self.stream_count:  int = reader.uint32()
        self.text_offset:   int = reader.uint32()
        self.text_size:     int = reader.uint32()
        self.unk_28:        int = reader.uint32()
        self.toc_csize:     int = reader.uint32() # csize: The size in the file
        self.bin_csize:     int = reader.uint32()
        self.text_csize:    int = reader.uint32()
        self.flags:         int = reader.uint32()
        self.reserved:      int = reader.uint32()

    @property
    def is_raw(self) -> bool: return self.flags == XBS_RAW_FLAG

    @property
    def toc_size(self) -> int: return self.entry_count * TOC_ENTRY_SIZE

    def pack(self) -> bytes: return struct.pack("<16I", *vars(self).values())

    def stream(self, name: str) -> tuple[int, int, int]:
        """Offset, stored size and real size of a stream."""
        if name == "binary": return self.bin_offset, self.bin_csize, self.bin_size
        if name == "text": return self.text_offset, self.text_csize, self.text_size
        return self.toc_offset, self.toc_csize, self.toc_size

    def validate(self, file_size: int, strict: bool) -> list[str]:
        """Raise when the archive can't be read, return warnings for everything that's only odd."""
        warnings: list[str] = []
        if self.magic != XBS_MAGIC:
            if strict: raise ValueError(f"unexpected magic 0x{self.magic:08X}")
            warnings.append(f"unexpected magic 0x{self.magic:08X}")
        if self.flags not in (0, XBS_RAW_FLAG): warnings.append(f"unknown flags 0x{self.flags:08X}")
        if self.stream_count != 3: warnings.append(f"stream count is {self.stream_count}, only 3 has been seen")
        if self.entry_count > MAX_ENTRY_COUNT: raise ValueError(f"entry count {self.entry_count} is implausible")

        for name in ("binary", "text", "toc"):
            offset, stored_size, size = self.stream(name)
            if size > MAX_POOL_SIZE: raise ValueError(f"{name} size {size} is implausible")
            if offset < HEADER_SIZE or offset + stored_size > file_size: raise ValueError(f"{name} stream (0x{offset:X} + 0x{stored_size:X}) lies outside the file")
            if self.is_raw and stored_size != size: raise ValueError(f"uncompressed file: {name} stored size {stored_size} != {size}")

        # Each block starts where the one before it ends, aligned
        for name, offset, expected in (("text", self.text_offset, align_up(self.bin_offset + self.bin_csize)),
                                       ("toc", self.toc_offset, align_up(self.text_offset + self.text_csize)),
                                       ("footer", self.footer_offset, align_up(self.toc_offset + self.toc_csize))):
            if offset != expected: warnings.append(f"{name} offset is 0x{offset:X}, the layout predicts 0x{expected:X}")
        if self.footer_offset + FOOTER_SIZE != file_size: warnings.append(f"the footer ends at 0x{self.footer_offset + FOOTER_SIZE:X}, the file at 0x{file_size:X}")
        return warnings

class XBSEntry():
    """One file in the TOC. The members stay in file order, the manifest goes through them."""
    def __init__(self, reader: Reader, index: int, strict: bool):
        self.index:      int = index
        self.name_raw: bytes = reader.read_raw(32)
        self.offset:     int = reader.uint32() # Inside its pool
        self.size:       int = reader.uint32()
        self.type:       int = reader.ubyte()
        self.unk_29:     int = reader.ubyte()
        self.unk_2a:     int = reader.ubyte()
        self.pad_2b:     int = reader.ubyte()
        self.pool:       int = reader.ubyte()
        self.unk_2d:     int = reader.ubyte()
        self.pad_2e:     int = reader.ushort()
        self.zero_30:    int = reader.uint32()
        self.alloc_size: int = reader.uint32()
        self.id:         int = reader.uint32()
        self.zero_3c:    int = reader.uint32()

        try: self.name: str = decode_name(self.name_raw, strict)
        except ValueError as error:
            if strict: raise ValueError(f"entry #{index}: {error}") from error
            self.name = f"_unnamed_{index:05d}"

    @property
    def type_name(self) -> str: return TYPE_NAMES.get(self.type, f"type{self.type}")

    def manifest_row(self, file: str) -> dict:
        """The entry's fields for manifest.json, with the name of the extracted file."""
        return {**vars(self), "name_raw": self.name_raw.hex(), "pool_name": POOL_NAMES[self.pool], "type_label": self.type_name, "file": file}

class XBS():
    """An XBS archive. `strict` False turns a bad magic and unreadable names into warnings."""
    def __init__(self, file_path: Path, strict: bool = True, data: bytes | None = None):
        """Parse `data` if it's given (An archive built in memory), otherwise the file."""
        self.file_path: Path = file_path
        self.data: bytes = file_path.read_bytes() if data is None else data
        if len(self.data) < HEADER_SIZE: raise ValueError(f"too small for a header ({len(self.data)} bytes)")

        self.header: XBSHeader = XBSHeader(Reader(self.data))
        self.warnings: list[str] = self.header.validate(len(self.data), strict)

        self.streams: dict[str, bytes] = {name: self.read_stream(name) for name in ("binary", "text", "toc")}
        """The unpacked pools and TOC."""

        reader = Reader(self.streams["toc"])
        self.entries: list[XBSEntry] = [XBSEntry(reader, index, strict) for index in range(self.header.entry_count)]
        self.warnings += self.check_entries()

    @property
    def footer(self) -> bytes: return self.data[self.header.footer_offset:self.header.footer_offset + FOOTER_SIZE]

    def read_stream(self, name: str) -> bytes:
        """Unpack a stream. It has to end exactly where the header says."""
        offset, stored_size, size = self.header.stream(name)
        data = self.data[offset:offset + stored_size]
        if self.header.is_raw: return data

        decompressor = zlib.decompressobj()
        try: unpacked = decompressor.decompress(data, size + 1) # Never unpacks more than one byte past the expected size
        except zlib.error as error: raise ValueError(f"{name}: {error}") from error
        if len(unpacked) > size: raise ValueError(f"{name}: unpacks past the {size} bytes the header says")
        if not decompressor.eof: raise ValueError(f"{name}: the stream doesn't end inside its {stored_size} bytes")
        if len(unpacked) != size: raise ValueError(f"{name}: unpacked {len(unpacked)} bytes, the header says {size}")
        if decompressor.unused_data: raise ValueError(f"{name}: {len(decompressor.unused_data)} bytes follow the stream")
        return unpacked

    def read_entry(self, entry: XBSEntry) -> bytes: return self.streams[POOL_NAMES[entry.pool]][entry.offset:entry.offset + entry.size]

    def check_entries(self) -> list[str]:
        """The files should fill each pool from start to end with no gaps, and have unique IDs."""
        problems: list[str] = []
        pools: dict[int, list[XBSEntry]] = {}
        for entry in self.entries:
            if entry.pool not in POOL_NAMES: raise ValueError(f"#{entry.index} {entry.name}: unknown pool {entry.pool}")
            if entry.size > entry.alloc_size: problems.append(f"#{entry.index} {entry.name}: size {entry.size} > allocated {entry.alloc_size}")
            pools.setdefault(entry.pool, []).append(entry)

        for pool, entries in pools.items():
            name, pool_size, cursor = POOL_NAMES[pool], len(self.streams[POOL_NAMES[pool]]), 0
            for entry in sorted(entries, key=lambda entry: (entry.offset, entry.alloc_size)):
                if entry.offset + entry.alloc_size > pool_size: problems.append(f"#{entry.index} {entry.name}: runs past the end of its pool")
                if entry.offset != cursor: problems.append(f"{name} pool: gap or overlap at #{entry.index} (0x{cursor:X} vs 0x{entry.offset:X})")
                cursor = entry.offset + entry.alloc_size
            if cursor != pool_size: problems.append(f"{name} pool: the files end at 0x{cursor:X}, the pool at 0x{pool_size:X}")

        duplicate_ids = [entry_id for entry_id, count in Counter(entry.id for entry in self.entries).items() if count > 1]
        if duplicate_ids: problems.append(f"duplicate IDs: {duplicate_ids[:10]}")
        return problems

    def build(self, compressed: bool) -> bytes:
        """Rebuild the archive, either for the game (ZLib) or uncompressed."""
        binary, text, toc = (zlib.compress(self.streams[name], ZLIB_LEVEL) if compressed else self.streams[name] for name in ("binary", "text", "toc"))

        header = XBSHeader(Reader(self.header.pack()))
        header.bin_offset    = HEADER_SIZE
        header.text_offset   = align_up(header.bin_offset + len(binary))
        header.toc_offset    = align_up(header.text_offset + len(text))
        header.footer_offset = align_up(header.toc_offset + len(toc))
        header.bin_csize     = len(binary)
        header.text_csize    = len(text)
        header.toc_csize     = len(toc)
        header.flags         = 0 if compressed else XBS_RAW_FLAG

        data = bytearray(header.footer_offset + FOOTER_SIZE)
        for offset, block in ((0, header.pack()), (header.bin_offset, binary), (header.text_offset, text), (header.toc_offset, toc), (header.footer_offset, self.footer)):
            data[offset:offset + len(block)] = block
        return bytes(data)

# =========
# COMMANDS
# =========

def extract_xbs(file_path: Path, output_dir: Path, by_type: bool = False, strict: bool = True) -> None:
    """Write every file and a manifest.json with the fields that have no place in the files themselves."""
    print(f"\nEXTRACTING XBS: {file_path}")
    xbs = XBS(file_path, strict)
    for warning in xbs.warnings: print(f"  WARNING: {warning}")
    print(f"  File Count: {len(xbs.entries)}")

    used_names: set[str] = set()
    rows: list[dict] = []
    output_dir.mkdir(parents=True, exist_ok=True)
    for entry in xbs.entries:
        # Names only hold a-z, 0-9, "_" and "." with no folders so they can't leave the output folder
        name = f"{entry.type_name}/{entry.name}" if by_type else entry.name
        if name in used_names:
            stem, dot, extension = name.rpartition(".")
            name = f"{stem}__{entry.id}.{extension}" if dot else f"{name}__{entry.id}"
        used_names.add(name)

        output_path = output_dir / name
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(xbs.read_entry(entry))
        rows.append(entry.manifest_row(name))

    manifest = {"archive": file_path.name, "header": vars(xbs.header), "footer_hex": xbs.footer.hex(), "warnings": xbs.warnings, "entries": rows}
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(f"EXTRACTION COMPLETE! {output_dir}")

def print_info(xbs: XBS) -> None:
    """Print the header, the integrity checks and what the archive holds."""
    print(f"{xbs.file_path.name}: {len(xbs.data)} bytes, {'uncompressed (DCMP)' if xbs.header.is_raw else 'compressed (game)'}, {len(xbs.entries)} files")
    for name in ("binary", "text", "toc"):
        offset, stored_size, size = xbs.header.stream(name)
        print(f"  {name:<6} @0x{offset:08X}  {stored_size:>9} -> {size:>9}")
    print(f"  footer @0x{xbs.header.footer_offset:08X}  {xbs.footer.hex(' ')}")
    for warning in xbs.warnings: print(f"  WARNING: {warning}")

    extensions = Counter(entry.name.rsplit(".", 1)[-1] for entry in xbs.entries)
    print(f"  Extensions: {', '.join(f'.{extension}={count}' for extension, count in extensions.most_common())}")

def print_list(xbs: XBS) -> None:
    """Print one line per file: index, ID, type, pool, offset, size and name."""
    for entry in xbs.entries: print(f"{entry.index:5d} {entry.id:>6d} {entry.type_name:>7} {POOL_NAMES[entry.pool]:>6} 0x{entry.offset:08X} {entry.size:>9}  {entry.name}")

def write_xbs(xbs: XBS, output_path: Path, compressed: bool, force: bool) -> None:
    """Write the rebuilt archive to a temporary file first, so a failed write never leaves half an archive behind."""
    if output_path.exists() and not force: raise ValueError(f"{output_path} exists (use --force to overwrite)")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = output_path.with_name(f"{output_path.name}.tmp")
    temporary_path.write_bytes(xbs.build(compressed))
    temporary_path.replace(output_path)
    print(f"Wrote {'compressed' if compressed else 'uncompressed'} {output_path}")

def self_test(xbs: XBS) -> bool:
    """Re-encode every name, then rebuild the archive uncompressed and compressed again and compare it with the original."""
    passed = True
    for entry in xbs.entries:
        if encode_name(entry.name) != entry.name_raw: print(f"Name mismatch on #{entry.index} {entry.name}"); passed = False

    raw_xbs = XBS(xbs.file_path, data=xbs.build(compressed=False))
    for warning in raw_xbs.warnings: print(f"WARNING: Uncompressed build: {warning}"); passed = False

    if xbs.header.is_raw: print("The input is uncompressed, nothing to compare the compressed build with.")
    elif raw_xbs.build(compressed=True) == xbs.data: print("Round trip: Byte-identical")
    else: print("Round trip: DIFFERENT bytes (The contents are still valid if info shows no warnings)"); passed = False

    print("SELF TEST PASSED!" if passed else "SELF TEST FAILED!")
    return passed

# =====
# MAIN
# =====

COMMANDS = {
    "info":       "header summary and integrity checks",
    "list":       "file names, types and sizes",
    "selftest":   "decompress -> compress round trip, byte compare",
    "extract":    "extract with the real names (+ manifest.json)",
    "decompress": "write an uncompressed XBS (for 010 Editor)",
    "compress":   "write a game-format (ZLib) XBS",
}

def run_command() -> bool:
    """Run one of the commands. False when the self test failed, everything else raises."""
    parser = argparse.ArgumentParser(description="Spider-Man: The Movie (Xbox) .XBS tool. Without a command, every file given is extracted next to itself.")
    parser.add_argument("--lenient", action="store_true", help="warn instead of failing on a bad magic or unreadable names")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in COMMANDS.items():
        command = commands.add_parser(name, help=description)
        command.add_argument("archive", type=Path)
        if name == "extract":
            command.add_argument("output", metavar="out_dir", type=Path)
            command.add_argument("--by-type", action="store_true", help="sort the files into one folder per type")
        elif name in ("decompress", "compress"):
            command.add_argument("output", type=Path)
            command.add_argument("--force", action="store_true", help="overwrite the output")
    args = parser.parse_args()

    if args.command == "extract": extract_xbs(args.archive, args.output, args.by_type, not args.lenient); return True

    xbs = XBS(args.archive, not args.lenient)
    if args.command == "selftest": return self_test(xbs)
    if args.command == "info": print_info(xbs)
    elif args.command == "list": print_list(xbs)
    else: write_xbs(xbs, args.output, args.command == "compress", args.force)
    return True

def main() -> None:
    if len(sys.argv) > 1 and (sys.argv[1] in COMMANDS or sys.argv[1].startswith("-")):
        try: sys.exit(0 if run_command() else 1)
        except (OSError, ValueError) as error: sys.exit(f"ERROR: {error}")

    if len(sys.argv) < 2: print("Usage: Drag and drop one or more .xbs files on top of this script. Run it with --help to see the other commands.")
    failed = False
    for argument in sys.argv[1:]:
        file_path = Path(argument)
        try: extract_xbs(file_path, file_path.parent / f"{file_path.stem}_extracted")
        except (OSError, ValueError) as error: print(f"ERROR: {argument}: {error}"); failed = True

    try: input("\nPress Enter to exit...")
    except EOFError: pass # Run without a console
    sys.exit(1 if failed else 0)

if __name__ == "__main__": main()
