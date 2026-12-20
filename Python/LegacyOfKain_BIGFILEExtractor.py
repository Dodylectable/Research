# ==========================================================================================
#   LEGACY OF KAIN BIGFILE EXTRACTOR
#       Extracts the original games' files that the remasters still ship.
#           Soul Reaver    BIGFILE.DAT                     (.pcm models/areas, sounds, etc.)
#           Soul Reaver 2  BIGFILE.DAT                     (.drm/.vrm models, areas, textures, etc.)
#           Defiance       bigfile.x64.dat | bigfilehd.dat (.x64.drm/.x64.vrm, etc.)
#
#       Usage: Drag and drop one or more archives on top of this script or:
#       python LegacyOfKain_BIGFILEExtractor.py <BIGFILE.DAT> [...]
#       Files go to "<BIGFILE name>_extracted" next to the archive with the games' own paths:
#           1\BIGFILE_extracted\kain2\object\raziel\raziel.pcm
#           2\BIGFILE_extracted\PCEnglish\raziel.drm (+ raziel.vrm)
#           bigfile.x64_extracted\PCEnglish\cemetery1a.x64.drm (+ .x64.vrm)
#
#       Names are hashes in all three archives. They're resolved from:
#           - LegacyOfKain_BIGFILENames.json next to this script (Every path is confirmed in the shipped archives)
#           - Defiance's own lists inside the archive (objectlist.txt and objlist.dat)
#           - Indra's BigfileLogger's filelist.txt next to the archive if there is one
#           - The remaster's loose OBJECT\ / TEX\ names next to a Soul Reaver archive
#       Everything else goes to "_unnamed\<HASH>[_<SIG>].<ext>", The extension comes from the hash's extension bits or the file's contents.
#
#       Authors: Dodylectable
# ==========================================================================================

import json, re, struct, sys
from pathlib import Path

SR1, SR2, DEFIANCE = "SR1", "SR2", "Defiance"

SR1_HASH_EXTENSIONS = ("pcm", "crm", "tim", "smp", "snd", "smf", "snf")
"""Soul Reaver's hashed extensions: An extension's index goes in the hash's low 3 bits."""

SR2_HASH_EXTENSIONS = ("drm", "vrm", "raw", "mus", "sam", "smf", "snf", "str")

DEFIANCE_OBJECT_TEXT = "\\SR3\\PCEnglish\\objectlist.txt"
DEFIANCE_OBJECT_DATA = "\\SR3\\PCEnglish\\objlist.dat"
"""uint count, then one 20-byte name per object."""

NAMES_FILE = "LegacyOfKain_BIGFILENames.json"

# =============
# READER CLASS
# =============

class Reader():
    """The parts of the add-ons' Reader this tool needs, with the same names."""
    def __init__(self, buf: bytes, is_little_endian: bool = True):
        self.data: bytes = buf
        self.offset: int = 0
        self.length: int = len(buf)
        self.LE: bool = is_little_endian

    def read(self, fmt: str) -> tuple:
        fmt = ("<" if self.LE else ">") + fmt
        result = struct.unpack_from(fmt, self.data, self.offset)
        self.offset += struct.calcsize(fmt)
        return result

    def read_array(self, fmt: str, count: int) -> list[tuple]: return [self.read(fmt) for _ in range(count)]
    def uint32(self) -> int: return self.read("I")[0]

    def read_fixed_string(self, length: int, encoding: str = "latin-1") -> str:
        """Read a fixed-width, null-padded string: `length` bytes are consumed, the text stops at the first null byte."""
        return self.read(f"{length}s")[0].split(b"\x00", 1)[0].decode(encoding)

# ============
# NAME HASHES
# ============

def crc32_mpeg2(path: str) -> int:
    """Defiance's hash: CRC-32/MPEG-2 of the lower-cased path, with a final XOR."""
    crc = 0xFFFFFFFF
    for byte in path.lower().encode("latin-1"):
        crc ^= byte << 24
        for _ in range(8): crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc ^ 0xFFFFFFFF

def split_hash_extension(path: str, extensions: tuple[str, ...]) -> tuple[bytes, int]:
    """The part of a path that gets hashed and its extension's index. An unknown extension counts as 0 and stays in the hashed part."""
    data = path.encode("latin-1")
    dot = data.find(b".")
    extension = data[dot + 1:].decode("latin-1").lower() if dot >= 0 else ""
    if extension in extensions: return data[:-4], extensions.index(extension)
    return data, 0

def sr1_hash_name(path: str) -> int:
    """Soul Reaver's hash: walks the path backwards and skips the backslashes. Letters are upper-cased and every character has 26 taken off."""
    data, extension = split_hash_extension(path, SR1_HASH_EXTENSIONS)
    total = xor = count = 0
    for character in reversed(data):
        if character == 0x5C: continue
        if 0x61 <= character <= 0x7A: character &= 0xDF
        character = ((character - 26) + 128) % 256 - 128 # Signed byte
        total += character
        xor ^= count * character
        count += 1
    return (extension | 8 * (xor | ((total | (count << 12)) << 12))) & 0xFFFFFFFF

def sr1_sig_letters(path: str) -> int:
    """Soul Reaver's fourth directory field: the 4 characters before the first ".", upper-cased. Tells apart the two files that share a hash."""
    stem = path.split("\\")[-1].split(".")[0]
    if len(stem) < 4: return 0xCAFFEEAD
    return Reader(stem[-4:].upper().encode("latin-1")).uint32()

def sr2_hash_name(path: str) -> int:
    """Soul Reaver 2's hash: walks the path backwards and XORs each character shifted by 3, 10, 17 and 24 bits in turn. Backslashes count."""
    data, extension = split_hash_extension(path, SR2_HASH_EXTENSIONS)
    value = 0
    for index, character in enumerate(reversed(data)):
        if 0x61 <= character <= 0x7A: character &= 0xDF
        character = (character if character < 128 else character - 256) - 26
        value ^= (character << (7 * (index % 4) + 3)) & 0xFFFFFFFF
    return (value | extension) & 0xFFFFFFFF

# ================
# BIGFILE ARCHIVE
# ================

class Bigfile():
    """A BIGFILE directory, the game is detected from its layout:
        - SR1:      {uint hash, uint size, uint offset, uint sig}[]
        - SR2:      uint hashes[], then {uint size, uint64 offset}[]
        - Defiance: uint hashes[], then {uint64 size, uint64 offset, uint64 compressed size}[]"""
    def __init__(self, file_path: Path):
        self.file_path: Path = file_path
        self.file = open(file_path, "rb")
        count = Reader(self.file.read(4)).uint32()
        self.game: str = self.detect_game(count, file_path.stat().st_size)

        self.entries: dict = {}
        """key -> (offset, size). The key is the hash, or (hash, sig) in SR1 since two of its files share a hash."""
        self.parse(count)

    def parse(self, count: int):
        """Read the whole directory."""
        self.file.seek(4)
        if self.game == SR1:
            for name_hash, size, offset, sig in Reader(self.file.read(16 * count)).read_array("4I", count): self.entries[(name_hash, sig)] = (offset, size)
            return

        hashes = Reader(self.file.read(4 * count)).read(f"{count}I")
        reader = Reader(self.file.read((12 if self.game == SR2 else 24) * count))
        for name_hash in hashes:
            if self.game == SR2: size, offset = reader.read("IQ")
            else:
                size, offset, compressed_size = reader.read("3Q")
                if compressed_size: print(f"  WARNING: {name_hash:08X} is compressed ({compressed_size} bytes), extracting it as stored.")
                size = compressed_size or size
            self.entries[name_hash] = (offset, size)

    def detect_game(self, count: int, file_size: int) -> str:
        """Try each layout on the first 32 entries: every file has to land past the directory and inside the archive."""
        sample_count = min(count, 32)
        def fits(rows: list[tuple[int, int]], directory_end: int) -> bool: return all(directory_end <= offset and offset + size <= file_size for size, offset in rows)

        self.file.seek(4 + 4 * count)
        table = self.file.read(24 * sample_count)
        if len(table) == 24 * sample_count:
            rows = Reader(table).read_array("3Q", sample_count)
            if all(compressed_size == 0 for _, _, compressed_size in rows) and fits([(size, offset) for size, offset, _ in rows], 4 + 28 * count): return DEFIANCE
        if len(table) >= 12 * sample_count and fits(Reader(table).read_array("IQ", sample_count), 4 + 16 * count): return SR2

        self.file.seek(4)
        table = self.file.read(16 * sample_count)
        if len(table) == 16 * sample_count:
            rows = Reader(table).read_array("4I", sample_count)
            if fits([(size, offset) for _, size, offset, _ in rows], 4 + 16 * count): return SR1
        raise ValueError("unrecognized BIGFILE layout")

    def key(self, path: str):
        """The directory key of a path."""
        if self.game == SR1: return sr1_hash_name(path), sr1_sig_letters(path)
        if self.game == SR2: return sr2_hash_name(path)
        return crc32_mpeg2(path)

    def read_entry(self, key) -> bytes:
        offset, size = self.entries[key]
        self.file.seek(offset)
        return self.file.read(size)

# ======
# NAMES
# ======

def read_known_names(bigfile: Bigfile) -> list[str]:
    """The curated list (Collisions already resolved). These win over everything guess_names() returns."""
    names_path = Path(__file__).resolve().parent / NAMES_FILE
    if names_path.exists(): return json.loads(names_path.read_text()).get(bigfile.game, [])
    print(f"  WARNING: {NAMES_FILE} not found next to the script, most files will come out unnamed.")
    return []

def read_defiance_objects(bigfile: Bigfile) -> set[str]:
    """Every object name in the archive's own two lists."""
    names: set[str] = set()
    text_key, data_key = bigfile.key(DEFIANCE_OBJECT_TEXT), bigfile.key(DEFIANCE_OBJECT_DATA)

    if text_key in bigfile.entries:
        lines = bigfile.read_entry(text_key).decode("latin-1").splitlines()[1:]
        names |= {line.split(",", 1)[1].strip() for line in lines if "," in line}
    if data_key in bigfile.entries:
        reader = Reader(bigfile.read_entry(data_key))
        names |= {reader.read_fixed_string(20) for _ in range(reader.uint32())}
    return names

def guess_names(bigfile: Bigfile) -> set[str]:
    """Extra names for hashes the curated list doesn't have. SR2's hash collides easily, so a guess never replaces a known name."""
    folder = bigfile.file_path.parent
    names: set[str] = set()

    log_path = folder / "filelist.txt"
    if log_path.exists(): names |= {line.strip() for line in log_path.read_text(encoding="latin-1").splitlines() if line.strip()}

    if bigfile.game == DEFIANCE:
        names |= {DEFIANCE_OBJECT_TEXT, DEFIANCE_OBJECT_DATA}
        for name in read_defiance_objects(bigfile): names |= {f"PCEnglish\\{name}.x64.drm", f"PCEnglish\\{name}.x64.vrm"}
        return names

    for loose_folder in (folder / "OBJECT", folder / "TEX"):
        if not loose_folder.is_dir(): continue
        for loose_path in loose_folder.iterdir():
            name = re.sub(r"_[^_]*$", "", loose_path.stem).lower()
            if bigfile.game == SR1: names.add(f"\\kain2\\object\\{name}\\{name}.pcm")
            else: names |= {f"PCEnglish\\{name}.drm", f"PCEnglish\\{name}.vrm"}
    return names

def resolve_names(bigfile: Bigfile) -> dict:
    """key -> path for every file that has a name."""
    names: dict = {}
    for name in [*read_known_names(bigfile), *sorted(guess_names(bigfile))]:
        key = bigfile.key(name)
        if key in bigfile.entries: names.setdefault(key, name)
    return names

def guess_extension(bigfile: Bigfile, name_hash: int, data: bytes) -> str:
    """An unnamed file's extension, from its contents or the hash's low 3 bits (SR1 and SR2 only)."""
    if data[:4] == b"DDS ": return "dds"
    if len(data) >= 8:
        version = Reader(data).uint32()
        if version == 11: return "x64.drm"
        if version == 8 and bigfile.game == SR2: return "drm"
    if bigfile.game == SR1 and name_hash & 7 < len(SR1_HASH_EXTENSIONS): return SR1_HASH_EXTENSIONS[name_hash & 7]
    if bigfile.game == SR2: return SR2_HASH_EXTENSIONS[name_hash & 7]
    return "bin"

def unnamed_path(bigfile: Bigfile, key, data: bytes) -> Path:
    """Where a file without a name goes."""
    if bigfile.game != SR1: return Path("_unnamed") / f"{key:08X}.{guess_extension(bigfile, key, data)}"
    name_hash, sig = key
    letters = re.sub(r"[^A-Za-z0-9]", "_", struct.pack("<I", sig).decode("latin-1"))
    return Path("_unnamed") / f"{name_hash:08X}_{letters}.{guess_extension(bigfile, name_hash, data)}"

# ===========
# EXTRACTION
# ===========

def extract_bigfile(file_path: Path) -> None:
    """Write every file next to the archive, under the game's own path when it's known."""
    print(f"\nEXTRACTING BIGFILE: {file_path}")
    bigfile = Bigfile(file_path)
    print(f"  Game: {bigfile.game}")
    print(f"  File Count: {len(bigfile.entries)}")

    names = resolve_names(bigfile)
    print(f"  Named Files: {len(names)} ({len(bigfile.entries) - len(names)} go to _unnamed)")

    output_dir = file_path.parent / f"{file_path.stem}_extracted"
    for key in bigfile.entries:
        data = bigfile.read_entry(key)
        # ".." is dropped too: filelist.txt is only a text file, its paths shouldn't lead out of the folder
        if key in names: output_path = output_dir.joinpath(*[part for part in re.split(r"[\\/]", names[key]) if part not in ("", "..")])
        else: output_path = output_dir / unnamed_path(bigfile, key, data)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(data)

    bigfile.file.close()
    print(f"EXTRACTION COMPLETE! {output_dir}")

def main() -> None:
    if len(sys.argv) < 2: print("Usage: Drag and drop BIGFILE.DAT or bigfile.x64.dat on top of this script.")

    for argument in sys.argv[1:]:
        try: extract_bigfile(Path(argument))
        except (OSError, ValueError, struct.error) as error: print(f"ERROR: {argument}: {error}")

    try: input("\nPress Enter to exit...")
    except EOFError: pass # Run without a console

if __name__ == "__main__": main()
