# ==========================================================================================
#   SPIDER-MAN 2 (PS2) PAK EXTRACTOR
#       Extracts Spider-Man 2's PS2 archives (`*.PAK`). Template: PAK.bt.
#
#       The movies and sounds archives use another layout and don't parse properly.
#
#       Usage: Drag and drop one or more .PAK files on top of this script, or:
#       python SpiderMan2PS2_Extractor.py <file.PAK> [...]
#       Files go to "<PAK name>_extracted" next to the archive.
#
#       Author: Dodylectable
# ==========================================================================================

import struct, sys
from pathlib import Path

PAK_HEADER_SIZE = 48
PAK_PATH_SIZE   = 32
"""A folder's path: 31 characters and a flag byte."""
PAK_ENTRY_SIZE  = 56

# =============
# READER CLASS
# =============

class Reader():
    """The parts of the add-ons' Reader this tool needs, with the same names."""
    def __init__(self, buf: bytes, is_little_endian: bool = True):
        self.data: bytes = buf
        self.offset: int = 0
        self.LE: bool = is_little_endian

    def skip(self, skip_by: int): self.offset += skip_by

    def read(self, fmt: str) -> tuple:
        fmt = ("<" if self.LE else ">") + fmt
        result = struct.unpack_from(fmt, self.data, self.offset)
        self.offset += struct.calcsize(fmt)
        return result

    def ubyte(self) -> int: return self.read("B")[0]
    def uint32(self) -> int: return self.read("I")[0]

    def read_fixed_string(self, length: int, encoding: str = "latin-1") -> str:
        """Read a fixed-width, null-padded string: `length` bytes are consumed, the text stops at the first null byte."""
        return self.read(f"{length}s")[0].split(b"\x00", 1)[0].decode(encoding)

# ============
# PAK ARCHIVE
# ============

class PAKEntry():
    """One file in the archive."""
    def __init__(self, reader: Reader):
        self.name: str = reader.read_fixed_string(31).strip()
        self.flag: int = reader.ubyte()

        self.offset: int = reader.uint32()
        """Relative to the header's data starting offset."""

        self.size: int = reader.uint32()
        reader.skip(8) # Reserved
        self.folder_id: int = reader.uint32()
        reader.skip(4) # Reserved

class PAK():
    """A PAK archive: the folder paths and the file listing. File data is only read on extraction."""
    def __init__(self, file_path: Path):
        self.file_path: Path = file_path
        self.folders: list[str] = []
        self.entries: list[PAKEntry] = []
        with open(file_path, "rb") as f: self.parse(f)

    def parse(self, f):
        """Parse the header, then the two tables it points to."""
        header = f.read(PAK_HEADER_SIZE)
        if len(header) < PAK_HEADER_SIZE: raise ValueError("Not a PAK: too small for the header")

        reader = Reader(header)
        reader.skip(16) # Magic
        self.data_offset: int = reader.uint32()
        entry_offset  = reader.uint32()
        entry_size    = reader.uint32()
        reader.skip(8) # Unknown Data Offset, Unknown Data Size
        folder_offset = reader.uint32()
        folder_size   = reader.uint32()

        f.seek(folder_offset)
        reader = Reader(f.read(folder_size))
        for _ in range(folder_size // PAK_PATH_SIZE):
            self.folders.append(reader.read_fixed_string(31).strip())
            reader.skip(1) # Flag

        f.seek(entry_offset)
        reader = Reader(f.read(entry_size))
        for _ in range(entry_size // PAK_ENTRY_SIZE): self.entries.append(PAKEntry(reader))

    def entry_path(self, entry: PAKEntry) -> str:
        """The file's path inside the archive. Files without a valid folder sit at the top."""
        folder = self.folders[entry.folder_id].replace("\\", "/").strip("/") if entry.folder_id < len(self.folders) else ""
        return f"{folder}/{entry.name}" if folder else entry.name

# ===========
# EXTRACTION
# ===========

def extract_pak(file_path: Path) -> None:
    """Write every file next to the archive, keeping the folders."""
    print(f"\nEXTRACTING PAK: {file_path}")
    pak = PAK(file_path)
    print(f"  Folder Count: {len(pak.folders)}")
    print(f"  File Count: {len(pak.entries)}")

    output_dir = file_path.parent / f"{file_path.stem}_extracted"
    with open(file_path, "rb") as f:
        for entry in pak.entries:
            output_path = output_dir / pak.entry_path(entry)
            if not output_path.resolve().is_relative_to(output_dir.resolve()):
                print(f"  WARNING: {pak.entry_path(entry)} points outside the output folder, skipped."); continue

            f.seek(pak.data_offset + entry.offset)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(f.read(entry.size))

    print(f"EXTRACTION COMPLETE! {output_dir}")

def main() -> None:
    if len(sys.argv) < 2: print("Usage: Drag and drop one or more .PAK files on top of this script.")

    for argument in sys.argv[1:]:
        try: extract_pak(Path(argument))
        except (OSError, ValueError, struct.error) as error: print(f"ERROR: {argument}: {error}")

    try: input("\nPress Enter to exit...")
    except EOFError: pass # Run without a console

if __name__ == "__main__": main()
