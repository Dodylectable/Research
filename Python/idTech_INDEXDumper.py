# ==========================================================================================
#   ID TECH / VOID ENGINE INDEX DUMPER
#       Dumps the file listing of an `*.index` to a CSV. Supports:
#           - Wolfenstein: The New Order / The Old Blood (id Tech 5)
#           - DOOM 2016 (id Tech 6)
#           - DEATHLOOP, Dishonored 2 and Death of The Outsider (VOID Engine)
#
#       Templates: INDEX_RESOURCES.bt (id Tech 5 and VOID), INDEX_D2016.bt, INDEX_D2.bt.
#       The games share the header, then each one stores its entries a bit differently.
#
#       Usage: Drag and drop one or more .index files on top of this script, or:
#       python idTech_INDEXDumper.py <file.index> [...]
#       It asks for the game once, then writes "<file>.index_dump.csv" next to each file.
#
#       Authors: Dodylectable
# ==========================================================================================

import csv, struct, sys
from pathlib import Path

WOLF, D2016, DLOOP, DISH2 = "WOLF", "D2016", "DLOOP", "DISH2"

GAMES = {
    WOLF:  "Wolfenstein: The New Order / The Old Blood",
    D2016: "DOOM 2016",
    DLOOP: "DEATHLOOP",
    DISH2: "Dishonored 2 / Death of The Outsider",
}
"""In menu order: the menu takes either the number or the short name."""

INDEX_HEADER_SIZE = 32
"""Type, magic (SER), file size and reserved bytes. The file count comes right after."""

SHARED_RESOURCE_FLAGS = (32, 32768)
"""Dishonored 2: The primary and secondary flags of a resource stored in the shared archives."""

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

    def skip(self, skip_by: int): self.offset += skip_by
    def seek(self, position: int): self.offset = position
    def remaining(self) -> int: return self.length - self.offset

    def read(self, fmt: str) -> tuple:
        fmt = ("<" if self.LE else ">") + fmt
        result = struct.unpack_from(fmt, self.data, self.offset)
        self.offset += struct.calcsize(fmt)
        return result

    def ubyte(self) -> int: return self.read("B")[0]
    def ushort(self) -> int: return self.read("H")[0]
    def uint32(self) -> int: return self.read("I")[0]
    def uint64(self) -> int: return self.read("Q")[0]

    def read_prefixed_string_int(self, encoding: str = "utf-8", errors: str = "ignore") -> str:
        """Read string length (based on an unsigned integer value) then read the actual string per said length."""
        length = self.uint32()
        if length > self.remaining(): raise ValueError(f"a string of {length} bytes at {self.offset} runs past the end of the file")
        self.offset += length
        return self.data[self.offset - length:self.offset].decode(encoding, errors)

# ===========
# INDEX FILE
# ===========

class INDEX():
    """An .index file. `entries` holds one dictionary per file, its keys are the CSV's columns."""
    def __init__(self, file_path: Path, game: str):
        self.file_path: Path = file_path
        self.game: str = game
        self.entries: list[dict] = []
        self.parse(Reader(file_path.read_bytes(), is_little_endian=False))

    def parse(self, reader: Reader):
        """The header is Big Endian in every game."""
        reader.seek(INDEX_HEADER_SIZE)
        file_count = reader.uint32()
        if self.game == WOLF: file_count = reader.uint32() # Total File Count, the one the listing uses

        for _ in range(file_count): self.entries.append(self.parse_entry(reader))
        if reader.remaining(): print(f"  WARNING: {reader.remaining()} unread byte(s) at the end. Is the right game selected?")

    def parse_entry(self, reader: Reader) -> dict:
        """String lengths are always Little Endian. The numbers are Big Endian, except in DEATHLOOP."""
        is_little_endian = self.game == DLOOP

        reader.LE = is_little_endian
        entry = {"resourceIndex": reader.uint32()}

        reader.LE = True
        entry["resourceType"] = reader.read_prefixed_string_int()
        entry["uncookedName"] = reader.read_prefixed_string_int()
        entry["cookedName"]   = reader.read_prefixed_string_int()

        reader.LE = is_little_endian
        if self.game == WOLF: reader.uint32() # Resource Offset
        else: reader.uint64()
        reader.uint32() # Size (Uncompressed)
        reader.uint32() # Size (Compressed)

        if self.game == WOLF:
            stream_data_count = reader.uint32()
            reader.skip(24 * stream_data_count) # Language[16], Offset, Size
            reader.uint32() # Use Bits
            reader.ubyte()  # Unknown
        elif self.game == D2016:
            reader.uint32() # Use Bits
            reader.ubyte()  # File ID
        elif self.game == DLOOP:
            reader.skip(12) # Reserved
            entry["archiveNumber"] = reader.ushort()
        elif self.game == DISH2:
            reader.skip(4) # Reserved
            flags = (reader.uint32(), reader.ushort())
            if flags == SHARED_RESOURCE_FLAGS: entry["resourceFlags"] = "Shared Resource"
            else: entry["resourceFlags"] = f"Primary: 0x{flags[0]:X}, Secondary: 0x{flags[1]:X}"
        return entry

# ========
# DUMPING
# ========

def ask_game() -> str:
    """Ask until the answer is a number from the menu or a game's short name."""
    print("\nSelect the game:")
    for number, (game, title) in enumerate(GAMES.items(), 1): print(f"  [{number}] {game:<5} ({title})")

    while True:
        answer = input("\nGame: ").strip().upper()
        if answer in GAMES: return answer
        if answer in [str(number) for number in range(1, len(GAMES) + 1)]: return list(GAMES)[int(answer) - 1]
        print(f"'{answer}' isn't on the list, type a number (1-{len(GAMES)}) or a short name ({', '.join(GAMES)}).")

def dump_index(file_path: Path, game: str) -> None:
    """Write the file listing next to the .index as a CSV."""
    print(f"\nDUMPING INDEX: {file_path}")
    index = INDEX(file_path, game)
    print(f"  File Count: {len(index.entries)}")
    if not index.entries: print("  WARNING: No entries to write."); return

    output_path = file_path.with_name(f"{file_path.name}_dump.csv")
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(index.entries[0]))
        writer.writeheader()
        writer.writerows(index.entries)
    print(f"DUMPING COMPLETE! {output_path}")

def main() -> None:
    if len(sys.argv) < 2: print("Usage: Drag and drop one or more .index files on top of this script.")
    else:
        game = ask_game()
        for argument in sys.argv[1:]:
            try: dump_index(Path(argument), game)
            except OSError as error: print(f"ERROR: {argument}: {error}")
            except ValueError as error: print(f"ERROR: {argument}: {error}. Is the right game selected?")
            except struct.error: print(f"ERROR: {argument}: the listing runs past the end of the file. Is the right game selected?")

    try: input("\nPress Enter to exit...")
    except EOFError: pass # Run without a console

if __name__ == "__main__": main()
