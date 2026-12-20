#---------------------------------------------------------------------------------------------------
# Terminal Reality Infernal Engine .POD Tool
#---------------------------------------------------------------------------------------------------
# Extracts and packs the POD archives of Terminal Reality's games (Layouts are covered in POD.bt):
#   POD1: Terminal Velocity, Fury3, Monster Truck Madness and some Nocturne archives (No magic)
#   POD2: Nocturne, Blair Witch
#   POD3: BloodRayne 1/2 (Terminal Cut), Aeon Flux
#   POD5: The Walking Dead: Survival Instinct, Silent Hill: Book of Memories
#   POD6: Ghostbusters: The Video Game (Remastered)
#
# Drag and drop a .POD onto this script to extract it into "<POD name>\" next to the archive or a folder to pack it into "<folder>.POD" (it asks for the POD revision, the description and, for POD6, compression).
# Command line:
#   python Infernal_PODTool.py <archive.pod> [-o <folder>] [--list] [--verify]
#   python Infernal_PODTool.py <folder> [--format 1|2|3|5|6] [--level] [--desc <text>] [--compress | --no-compress] [-o <archive.pod>]
#
# The file table is sorted by lower-cased name.
# Data is 32-aligned in BloodRayne 2, Aeon Flux and The Walking Dead, unaligned in BloodRayne 1 (--align 1) and 16-aligned in Ghostbusters.
# Only Ghostbusters compresses files (zlib, level 9).
#
# Checksums (POD2/POD3/POD5) are CRC-32/MPEG-2: poly 0x04C11DB7, init 0xFFFFFFFF, not reflected, no final XOR.
#   POD2 header +0x04 covers [0x08, EOF);
#   POD3/POD5 header +0x04 covers [0x08, header end), +0x10C the file table and names, +0x11C the audit trail;
#   each entry's covers its stored bytes (an empty file gets 0xFFFFFFFF in Aeon Flux, 0 in The Walking Dead).
#
# Silent Hill: Book of Memories' level packages (PP2<level>.POD) are POD5 archives with 32-byte entries instead of 28, no checksums, unaligned data and a hash of each file's name, which the game looks files up by. --level packs one.
#
# The audit trail is the developers' log of adds, removes and changes.
# Extraction saves it as "<folder>_audit.bin" (+ a readable .txt) next to the output folder and restores each file's timestamp and packing reads both back so an unmodified folder repacks into the same archive.
#---------------------------------------------------------------------------------------------------

import os, re, sys, zlib, struct, argparse
from pathlib import Path
from collections import namedtuple

HEADER_SIZE      = {1: 84, 2: 96, 3: 288, 5: 368, 6: 128}
ENTRY_SIZE       = {1: 40, 2: 20, 3: 20, 5: 28, 6: 24}
DATA_ALIGN       = {1: 1, 2: 1, 3: 32, 5: 32, 6: 16}
NAME_CASE        = {1: str.upper, 2: str.upper, 3: str.upper, 5: str.lower, 6: str.lower}
DEFAULT_REVISION = {3: 1000, 5: 1000, 6: 1000} # Ghostbusters' PATCH.POD has 992, BloodRayne 1's language PODs 1020-1236
COMPRESSED       = (6,)
GAMES            = {1: "Terminal Velocity, Fury3, Monster Truck Madness", 2: "Nocturne, Blair Witch", 3: "BloodRayne 1/2, Aeon Flux", 5: "The Walking Dead: Survival Instinct, Silent Hill: Book of Memories", 6: "Ghostbusters: The Video Game"}

ZLIB             = 8
AUDIT_SIZE       = 312
LEVEL_ENTRY_SIZE = 32
LEVEL_REVISION   = 4096
AUDIT_ACTIONS    = {0: "add", 1: "remove", 2: "change"}

Entry = namedtuple("Entry", "name offset size raw_size flags timestamp checksum")

# -----------
# CHECKSUMS
# -----------

BIT_REVERSED = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))

def reverse32(value: int) -> int: return int(f"{value:032b}"[::-1], 2)

def crc_mpeg2(data: bytes, crc: int = 0xFFFFFFFF) -> int:
    """CRC-32/MPEG-2, run through zlib's reflected CRC-32 on bit-reversed bytes (a byte loop is far too slow for these archives)."""
    return reverse32(zlib.crc32(data.translate(BIT_REVERSED), reverse32(crc) ^ 0xFFFFFFFF) ^ 0xFFFFFFFF)

def file_crc(data: bytes, version: int) -> int: return 0 if version == 5 and not data else crc_mpeg2(data)

def name_hash(name: str) -> int:
    """The last word of a level package's entries."""
    value = 0
    for c in name.upper().encode("latin-1"): value = (value + c) * 314159821 % 4294967291
    return value

# ---------
# READING
# ---------

def read_name(raw: bytes) -> str: return raw.split(b"\x00", 1)[0].decode("latin-1")

class Pod:
    def __init__(self, path):
        self.path = Path(path)
        self.f = open(self.path, "rb")
        self.size = self.path.stat().st_size
        self.description, self.revision, self.priority, self.audit_count = "", 0, 0, 0
        self.header_crc = self.index_crc = None
        self.level = False
        magic = self.f.read(4)
        entry_size = None

        if magic[:3] != b"POD":
            self.version = 1
            count = struct.unpack("<I", magic)[0]
            self.description = read_name(self.f.read(80))
            self.table = 84
        elif magic == b"POD6":
            self.version = 6
            count, self.revision, self.table, names_size = struct.unpack("<4I", self.f.read(16))
            names = self.table + count * 24
        elif magic in (b"POD2", b"POD3", b"POD5"):
            self.version = int(magic[3:])
            self.header_crc = struct.unpack("<I", self.f.read(4))[0]
            self.description = read_name(self.f.read(80))
            count, self.audit_count = struct.unpack("<2I", self.f.read(8))
            if self.version == 2:
                self.table = 96
                names = self.table + count * 20
            else:
                self.revision, self.priority = struct.unpack("<2I", self.f.read(8))
                self.f.seek(0x108)
                self.table, self.index_crc, names_size = struct.unpack("<3I", self.f.read(12))
                # POD5 entries are 28 or 32 bytes and the header doesn't say which: find the names from the end of the file.
                self.audit_offset = self.size - self.audit_count * AUDIT_SIZE
                names = self.audit_offset - names_size
                if count: entry_size, rest = divmod(names - self.table, count)
                self.level = entry_size == LEVEL_ENTRY_SIZE
        else: raise ValueError(f"{self.path.name} is not a POD archive (magic {magic!r})")

        if entry_size is None: entry_size = ENTRY_SIZE[self.version]
        if self.version in (3, 5) and count and (rest or entry_size != ENTRY_SIZE[self.version] and not self.level):
            raise ValueError(f"{self.path.name}: the file table and the names don't line up ({count} entries of {entry_size} bytes)")
        self.f.seek(self.table)
        table = self.f.read(count * entry_size)
        if self.version != 1:
            self.f.seek(names)
            strings = self.f.read(self.size - names)

        self.entries = []
        for i in range(count):
            if self.version == 1:
                raw_name, size, offset = struct.unpack_from("<32s2I", table, 40 * i)
                self.entries.append(Entry(read_name(raw_name), offset, size, size, 0, 0, 0))
                continue
            if self.version in (2, 3):
                name, size, offset, timestamp, checksum = struct.unpack_from("<5I", table, 20 * i)
                raw_size, flags = size, 0
            elif self.version == 5:
                name, size, offset, raw_size, flags, timestamp = struct.unpack_from("<6I", table, entry_size * i)
                checksum = struct.unpack_from("<I", table, entry_size * (i + 1) - 4)[0]
            else:
                name, size, offset, raw_size, flags, unused = struct.unpack_from("<6I", table, 24 * i)
                timestamp = checksum = 0
            self.entries.append(Entry(read_name(strings[name:name + 1024]), offset, size, raw_size, flags, timestamp, checksum))

        if self.version == 2: self.audit_offset = max((e.offset + e.size for e in self.entries), default=self.size)

    def read(self, entry: Entry) -> bytes:
        self.f.seek(entry.offset)
        data = self.f.read(entry.size)
        return zlib.decompress(data) if entry.flags & ZLIB and data else data

    def read_audit(self) -> bytes:
        self.f.seek(self.audit_offset)
        return self.f.read(self.audit_count * AUDIT_SIZE)

    def crc_range(self, start: int, end: int) -> int:
        self.f.seek(start)
        crc = 0xFFFFFFFF
        while start < end:
            chunk = self.f.read(min(1 << 24, end - start))
            crc = crc_mpeg2(chunk, crc)
            start += len(chunk)
        return crc

    def check(self, files=True) -> list:
        """Every checksum the archive carries; returns the failures."""
        problems = []
        if self.level: return [f"name hash of {e.name}" for e in self.entries if name_hash(e.name) != e.checksum]
        if self.header_crc is not None:
            end = self.size if self.version == 2 else HEADER_SIZE[self.version]
            if self.crc_range(8, end) != self.header_crc: problems.append("header checksum")
        if self.index_crc is not None and self.crc_range(self.table, self.audit_offset) != self.index_crc: problems.append("index checksum")
        if files and self.version in (2, 3, 5):
            for e in self.entries:
                self.f.seek(e.offset)
                if file_crc(self.f.read(e.size), self.version) != e.checksum: problems.append(f"checksum of {e.name}")
        return problems

    def close(self): self.f.close()

def audit_lines(blob: bytes) -> list:
    lines = []
    for i in range(0, len(blob), AUDIT_SIZE):
        user, timestamp, action, path, file_timestamp, file_size = struct.unpack_from("<32s2I264s2I", blob, i)
        lines.append(f"{timestamp:>10}  {read_name(user):<16} {AUDIT_ACTIONS.get(action, action):<7} {read_name(path)}  ({file_size} bytes, {file_timestamp})")
    return lines

def safe_path(name: str) -> Path:
    """Archives are untrusted: drop drive letters, '..' and characters Windows can't hold."""
    parts = [p.strip().rstrip(".") for p in name.replace("\\", "/").split("/")]
    parts = [re.sub(r'[<>:"|?*\x00-\x1f]', "_", p) for p in parts if p not in ("", "..") and not re.fullmatch(r"[A-Za-z]:", p)]
    return Path(*parts) if parts else Path("unnamed")

# ------------
# EXTRACTING
# ------------

def list_pod(pod: Pod):
    for i, e in enumerate(pod.entries): print(f"{i:>6}  {e.offset:>#12x}  {e.size:>11}  {e.raw_size:>11}  {'zlib' if e.flags & ZLIB else '    '}  {e.name}")

def extract_pod(pod: Pod, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    for e in pod.entries:
        target = out_dir / safe_path(e.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pod.read(e))
        if pod.version in (2, 3, 5): os.utime(target, (e.timestamp, e.timestamp))
        print(f"  {e.name} ({e.raw_size} bytes)")
    if pod.audit_count:
        blob = pod.read_audit()
        stem = out_dir.parent / f"{out_dir.name}_audit"
        stem.with_suffix(".bin").write_bytes(blob)
        stem.with_suffix(".txt").write_text("\n".join(audit_lines(blob)) + "\n", encoding="utf-8")
        print(f"Audit trail ({pod.audit_count} records) saved to {stem.name}.bin / .txt")
    print(f"\nExtracted {len(pod.entries)} files to: {out_dir}")

# ---------
# PACKING
# ---------

def pack_folder(folder: Path, out_path: Path, version: int, description="", compress=False, revision=None, priority=None, audit=b"", align=None, level=False):
    files = [p for p in folder.rglob("*") if p.is_file() and p.name.lower() not in ("desktop.ini", "thumbs.db")]
    name_case = str if level else NAME_CASE[version]
    names = {name_case(str(p.relative_to(folder)).replace("/", "\\")): p for p in files}
    # The file table is sorted by the lower-cased name as raw bytes ('_' sorts between upper and lower case letters).
    order = sorted(names, key=lambda n: n.lower().encode("latin-1"))
    if revision is None: revision = LEVEL_REVISION if level else DEFAULT_REVISION.get(version, 0)
    if priority is None: priority = 0 if level else 1000
    if version in (1, 6) or level: audit = b""
    if align is None or level: align = 1 if level else DATA_ALIGN[version]   # the level loader sizes a file by the next one's offset
    if level and not description: description = out_path.name.upper()
    count = len(order)

    strings, name_offsets = bytearray(), []
    for name in order:
        name_offsets.append(len(strings))
        strings += name.encode("latin-1") + b"\x00"
        if version == 6: strings += bytes(-len(strings) % 16)   # POD6 pads each name to a multiple of 16
    table_size = count * ENTRY_SIZE[version] + (len(strings) if version != 1 else 0)

    out = open(out_path, "wb+")
    out.write(bytes(HEADER_SIZE[version] + (table_size if version <= 2 else 0)))
    entries = []
    for name in order:
        data = names[name].read_bytes()
        stored, flags = data, 0
        if compress and version in COMPRESSED: # Ghostbusters keeps a file compressed only at 75% of its size or less and flags empty files as compressed.
            packed = zlib.compress(data, 9) if data else b""
            if len(packed) * 4 <= len(data) * 3: stored, flags = packed, ZLIB
        out.write(bytes(-out.tell() % align))
        entries.append(Entry(name, out.tell(), len(stored), len(data), flags, int(names[name].stat().st_mtime), name_hash(name) if level else file_crc(stored, version)))
        out.write(stored)
        print(f"  {name} ({len(data)} bytes{', zlib' if flags else ''})")
    if version == 2: out.write(audit)
    if version == 6: out.write(bytes(-out.tell() % 16))

    table = bytearray()
    for e, name_offset in zip(entries, name_offsets):
        if version == 1: table += struct.pack("<32s2I", e.name.encode("latin-1"), e.size, e.offset)
        elif version in (2, 3): table += struct.pack("<5I", name_offset, e.size, e.offset, e.timestamp, e.checksum)
        elif level: table += struct.pack("<8I", name_offset, e.size, e.offset, e.raw_size, e.flags, e.timestamp, 0, e.checksum)
        elif version == 5: table += struct.pack("<7I", name_offset, e.size, e.offset, e.raw_size, e.flags, e.timestamp, e.checksum)
        else: table += struct.pack("<6I", name_offset, e.size, e.offset, e.raw_size, e.flags, 0)
    if version != 1: table += strings
    table_offset = HEADER_SIZE[version] if version <= 2 else out.tell()
    out.seek(table_offset)
    out.write(table)
    if version in (3, 5): out.write(audit)

    desc = description.encode("latin-1")[:79].ljust(80, b"\x00")
    if version == 1: header = struct.pack("<I80s", count, desc)
    elif version == 6: header = struct.pack("<4s4I108x", b"POD6", count, revision, table_offset, len(strings))
    else:
        header = struct.pack("<4sI80s2I", f"POD{version}".encode(), 0, desc, count, len(audit) // AUDIT_SIZE)
        if level: header += struct.pack("<2I160x6I80x", revision, priority, table_offset, 0, len(strings), 0, 0, 0)
        elif version != 2:
            header += struct.pack("<2I160x6I", revision, priority, table_offset, crc_mpeg2(table), len(strings), 0, 0xFFFFFFFF, crc_mpeg2(audit))
            header = header.ljust(HEADER_SIZE[version], b"\x00")
            header = header[:4] + struct.pack("<I", crc_mpeg2(header[8:])) + header[8:]
    out.seek(0)
    out.write(header)
    if version == 2: # POD2's header checksum covers the whole archive after it
        out.seek(8)
        crc = 0xFFFFFFFF
        while chunk := out.read(1 << 24): crc = crc_mpeg2(chunk, crc)
        out.seek(4)
        out.write(struct.pack("<I", crc))
    out.close()
    print(f"\nPacked {count} files into: {out_path}")

# -----
# MAIN
# -----

def ask_version() -> int:
    for version, games in GAMES.items(): print(f"  {version}. POD{version} ({games})")
    while True:
        answer = input("POD revision to write: ").strip().upper().replace("POD", "")
        if answer.isdigit() and int(answer) in GAMES: return int(answer)

def run(target: Path, args):
    if target.is_dir():
        version = 5 if args.level else args.format or ask_version()
        level = args.level or (args.format is None and version == 5 and input("Silent Hill level package (PP2<level>.POD)? [y/N]: ").strip().lower() == "y")
        description = args.desc if args.desc is not None or version == 6 else input("Archive description (Enter for none): ")
        compress = args.compress
        if compress is None: compress = version in COMPRESSED and input("Compress with zlib? [Y/n]: ").strip().lower() != "n"
        out_path = Path(args.out) if args.out else target.with_suffix(".POD")
        audit_path = Path(args.audit) if args.audit else target.parent / f"{target.name}_audit.bin"
        audit = audit_path.read_bytes() if audit_path.is_file() else b""
        if audit: print(f"Embedding the audit trail from {audit_path.name}")
        pack_folder(target, out_path, version, description or "", compress, args.revision, args.priority, audit, args.align, level)
        pod = Pod(out_path)
        problems = pod.check()
        pod.close()
        if problems: print("Check failed: " + ", ".join(problems))
        return

    pod = Pod(target)
    print(f"POD{pod.version}, {len(pod.entries)} files" + (f', "{pod.description}"' if pod.description else "")
          + (f", revision {pod.revision}" if pod.revision else "") + (f", priority {pod.priority}" if pod.priority else "")
          + (", level package" if pod.level else ""))
    if args.list: list_pod(pod)
    elif args.verify:
        problems = pod.check()
        if pod.level: print("\n".join(problems) or "All name hashes match (level packages have no checksums).")
        else: print("\n".join(problems) or ("All checksums match." if pod.version in (2, 3, 5) else f"POD{pod.version} has no checksums."))
    else: extract_pod(pod, Path(args.out) if args.out else target.parent / target.stem)
    pod.close()

if __name__ == "__main__":
    print("===============================================")
    print("  Terminal Reality Infernal Engine .POD Tool")
    print("===============================================")

    parser = argparse.ArgumentParser(description="Extract or pack Terminal Reality POD archives.")
    parser.add_argument("targets", nargs="*", help=".POD archives to extract, folders to pack")
    parser.add_argument("-o", "--out", help="output folder (extract) or archive (pack)")
    parser.add_argument("-l", "--list", action="store_true", help="list the archive's files")
    parser.add_argument("--verify", action="store_true", help="check every checksum in the archive")
    parser.add_argument("--format", type=int, choices=sorted(GAMES), help="POD revision to write")
    parser.add_argument("--level", action="store_true", help="write a Silent Hill: Book of Memories level package (POD5, 32-byte entries)")
    parser.add_argument("--desc", help="archive description (POD1/2/3/5)")
    parser.add_argument("--compress", action="store_true", default=None, help="zlib-compress files (POD6)")
    parser.add_argument("--no-compress", action="store_false", dest="compress")
    parser.add_argument("--revision", type=int, help="header revision (1000 by default)")
    parser.add_argument("--priority", type=int, help="header priority (POD3/POD5, 1000 by default)")
    parser.add_argument("--audit", help="audit trail to embed (POD2/POD3/POD5; default <folder>_audit.bin)")
    parser.add_argument("--align", type=int, help="data alignment (POD3/POD5 32, POD6 16; BloodRayne 1's archives use 1)")
    args = parser.parse_args()

    if not args.targets:
        parser.print_help()
    for target in args.targets:
        try: run(Path(target), args)
        except Exception as e: print(f"Error with {target}: {e}")
    try: input("\nPress Enter to exit...")
    except EOFError: pass
