# ===============================================================================
# Daredevil: Man Without Fear (PS2 Prototype) Archive Extractor
# This script either decompresses or extracts any of the game's .RLE archives
# Decompression converts the file from RLE to DAT, Extraction is self explanatory
# Default drag and drop option is extraction.
#
#  Options:
#     -d, --decompress   only unwrap the RLE -> <stem>.dat (skip extraction)
#     -f, --force        overwrite existing output folder/file
#         --no-pause     don't wait for a keypress on exit (Windows drag-drop)
#
# Author: Dodylectable
# ===============================================================================

import sys, os, struct, argparse, shutil

# ---------------------------------------------------------------------------
# Named Constants
# ---------------------------------------------------------------------------
OP_OPEN   = 0x80   # ptr + cstring     begin resource, records its path
OP_S81    = 0x81   # ptr + u32         loader bookkeeping
OP_S82    = 0x82   # ptr + u32         loader bookkeeping (most frequent)
OP_BLK83  = 0x83   # ptr + 16 bytes    fixed 16-byte record
OP_DECL84 = 0x84   # ptr + u32         size / allocation hint
OP_DATA   = 0x85   # ptr + len + bytes sequential read -> ptr
OP_DECL86 = 0x86   # ptr + len         size pre-declaration (no payload)
OP_MARK87 = 0x87   # u32               section marker / return code (no ptr)
OP_DATA89 = 0x89   # ptr + len + bytes alternate DATA (treated like 0x85)

DATA_OPS  = (OP_DATA, OP_DATA89)
# Fixed-width, payload-less opcodes -> total byte length INCLUDING the tag.
FIXED_LEN = {OP_S81: 9, OP_S82: 9, OP_BLK83: 21, OP_DECL84: 9, OP_DECL86: 9, OP_MARK87: 5}

RW_VERSION = 0x1803FFFF
PNG_MAGIC  = b'\x89PNG\r\n\x1a\n'

def u32(d, o): return struct.unpack_from('<I', d, o)[0]

# ---------------------------------------------------------------------------
#  1) RLE container
# ---------------------------------------------------------------------------
def rle_decompress(data: bytes) -> bytes:
    """[0:4] = u32 LE uncompressedSize. Then a token stream:
         CTRL = ctrl byte
         if CTRL & 0x80 == 0:  copy next  CTRL       bytes verbatim (literal run)
         else:                 emit (CTRL & 0x7F) copies of the next byte (repeat)
       Decodes to exactly uncompressedSize and consumes the input fully.
    """
    if len(data) < 4: raise ValueError("file too small to be a .RLE")
    uncompressedSize = struct.unpack_from('<I', data, 0)[0]
    out = bytearray(uncompressedSize)      # preallocate: exact size is known
    w = 0
    p = 4
    n = len(data)
    while p < n:
        ctrl = data[p]; p += 1
        if ctrl & 0x80 == 0:               # literal run
            out[w:w + ctrl] = data[p:p + ctrl]
            p += ctrl; w += ctrl
        else:                              # repeat run
            count = ctrl & 0x7F
            out[w:w + count] = bytes([data[p]]) * count
            p += 1; w += count
    if w != uncompressedSize: raise ValueError(f"RLE size mismatch: wrote {w}, header said {uncompressedSize}")
    return bytes(out)

def rle_compress(data: bytes) -> bytes:
    """Round-trip encoder (repeat runs >=2, literal spans up to 0x7F). Not used
    by the CLI, but kept so the toolkit can re-pack a modified stream."""
    out = bytearray(struct.pack('<I', len(data)))
    i = 0; n = len(data)
    while i < n:
        run = 1
        while i + run < n and run < 0x7F and data[i + run] == data[i]:
            run += 1
        if run >= 2: out.append(0x80 | run); out.append(data[i]); i += run
        else:
            start = i; i += 1
            while i < n and (i - start) < 0x7F:
                if i + 1 < n and data[i] == data[i + 1]: break
                i += 1
            span = data[start:i]
            out.append(len(span)); out += span
    return bytes(out)

# ---------------------------------------------------------------------------
#  2) FFDAT tagged opcode stream
# ---------------------------------------------------------------------------
class Resource:
    """One named resource (opened by OP_OPEN). Only DATA reads whose destination
    equals this resource's own runtimePointer are part of its file; reads to any
    other pointer belong to the interleaved object-pack stream."""
    __slots__ = ('name', 'runtimePointer', 'dataReads', 'nameOffset')

    def __init__(self, name, runtimePointer, nameOffset):
        self.name = name
        self.runtimePointer = runtimePointer
        self.dataReads = []            # list of (fileOffset, length)
        self.nameOffset = nameOffset

    @property
    def dataBytes(self):               # reconstructed file size
        return sum(length for _, length in self.dataReads)

    @property
    def dataCount(self):               # number of counted DATA reads
        return len(self.dataReads)

def parse_ffdat(data: bytes):
    """Walk the opcode stream. Returns (resources, opcodeHistogram)."""
    n = len(data); p = 0
    resources = []; current = None; histogram = {}
    while p < n:
        tag = data[p]
        histogram[tag] = histogram.get(tag, 0) + 1
        if tag == OP_OPEN:                                 # OPEN: ptr + cstring
            runtimePointer = u32(data, p + 1)
            end = data.index(0, p + 5)
            name = data[p + 5:end].decode('latin1', 'replace')
            current = Resource(name, runtimePointer, p)
            resources.append(current)
            p = end + 1
        elif tag in DATA_OPS:                              # DATA: ptr + len + bytes
            dataPointer = u32(data, p + 1)
            dataLength  = u32(data, p + 5)
            payloadOff  = p + 9
            if current is not None and dataPointer == current.runtimePointer: current.dataReads.append((payloadOff, dataLength))
            p = payloadOff + dataLength
        elif tag in FIXED_LEN:                             # bookkeeping / decl
            p += FIXED_LEN[tag]
        else: raise ValueError(f"unknown FFDAT opcode 0x{tag:02x} at 0x{p:x}")
    return resources, histogram

def rebuild(data: bytes, res: Resource) -> bytes:
    """Concatenate, in stream order, the payloads of this resource's DATA reads."""
    out = bytearray()
    for off, length in res.dataReads:
        out += data[off:off + length]
    return bytes(out)

# ---------------------------------------------------------------------------
#  3) RenderWare stream sniffing (classification / validation utility)
# ---------------------------------------------------------------------------
RW_TYPES = {0x01:'Struct', 0x02:'String', 0x03:'Extension', 0x06:'Texture',
            0x07:'Material', 0x08:'MaterialList', 0x0B:'World', 0x0E:'FrameList',
            0x0F:'Geometry', 0x10:'Clump', 0x14:'Atomic', 0x15:'TextureNative',
            0x16:'TextureDictionary', 0x1A:'GeometryList', 0x1B:'Animation',
            0x24:'MorphPLG', 0x116:'SkinPLG', 0x11E:'HAnimPLG', 0x50E:'BinMeshPLG'}

def classify(blob: bytes) -> str:
    if len(blob) >= 8 and blob[:8] == PNG_MAGIC: return 'png'
    if len(blob) >= 12:
        t, s, v = struct.unpack_from('<III', blob, 0)
        if (v & 0xFFFF) == 0xFFFF and t in RW_TYPES and 0 < s <= len(blob): return f'rw:{RW_TYPES[t]}'
    if blob[:1].isalpha() or (blob[:1] in (b'#', b'[', b'/')): return 'text?'
    return 'raw'

# ---------------------------------------------------------------------------
#  4) Object pack  (second, interleaved stream)
# ---------------------------------------------------------------------------
#   The level's gameplay assets (character + prop clumps, animation clips,
#   helper/path nodes) are streamed as a batch into a single ping-pong buffer
#   with NO 0x80 name record. Each entry is self-describing:
#
#       [u32 id] [u32 nameLen] [u32 rwVer=0x1803FFFF] [name(nameLen)]
#       [u32 chunkType] [u32 chunkSize] [u32 rwVer] [chunkSize bytes]
#
#   Reconstruct by concatenating, in stream order, every DATA read whose dest
#   ptr is the pack buffer, then walk the records structurally.
# ---------------------------------------------------------------------------
def detect_pack_buffer(data: bytes) -> int:
    """The pack lives in whichever ping-pong buffer carries the most inline
    'objects/' name records. The address differs per level (0x00AB6C40 in
    000/001, 0x00CDE400 in 002), so detect it rather than hard-code it."""
    import collections
    n = len(data); p = 0; hits = collections.Counter()
    while p < n:
        tag = data[p]
        if tag == OP_OPEN:
            p = data.index(0, p + 5) + 1
        elif tag in DATA_OPS:
            dp = u32(data, p + 1); dl = u32(data, p + 5); po = p + 9
            if b'objects/' in data[po:po + dl]:
                hits[dp] += 1
            p = po + dl
        elif tag in FIXED_LEN:
            p += FIXED_LEN[tag]
        else:
            break
    return hits.most_common(1)[0][0] if hits else 0

def reconstruct_buffer(data: bytes, wantPointer: int) -> bytes:
    """Concatenate, in stream order, every DATA payload written to wantPointer."""
    out = bytearray(); n = len(data); p = 0
    while p < n:
        tag = data[p]
        if tag == OP_OPEN:
            p = data.index(0, p + 5) + 1
        elif tag in DATA_OPS:
            dp = u32(data, p + 1); dl = u32(data, p + 5); po = p + 9
            if dp == wantPointer:
                out += data[po:po + dl]
            p = po + dl
        elif tag in FIXED_LEN:
            p += FIXED_LEN[tag]
        else:
            break
    return bytes(out)

def parse_object_pack(data: bytes):
    """Return a list of dicts {name, type, size, blob} for the object pack."""
    packPointer = detect_pack_buffer(data)
    if not packPointer:
        return []
    concat = reconstruct_buffer(data, packPointer)
    idx = concat.find(b'objects/')                # first inline name record
    if idx < 0:
        return []
    q = idx - 12                                  # back up to [id][nameLen][ver]
    items = []; n = len(concat)
    while 0 <= q and q + 12 <= n:
        ver = u32(concat, q + 8)
        nlen = u32(concat, q + 4)
        if ver != RW_VERSION or not (2 <= nlen <= 128):
            break
        name = concat[q + 12:q + 12 + nlen].split(b'\x00')[0].decode('latin1', 'replace')
        body = q + 12 + nlen
        if body + 12 > n:
            break
        ctype, csize, cver = struct.unpack_from('<III', concat, body)
        if cver != RW_VERSION or csize > n - body - 12:
            break
        blob = concat[body:body + 12 + csize]     # full nested RW/FF chunk
        items.append({'name': name, 'type': ctype, 'size': csize, 'blob': blob})
        q = body + 12 + csize
    return items

# ---------------------------------------------------------------------------
#  5) Extraction
# ---------------------------------------------------------------------------
def load_any(path: str) -> bytes:
    """Accept a .RLE (auto-decompress) or an already-decompressed .dat."""
    with open(path, 'rb') as fh:
        raw = fh.read()
    if path.lower().endswith('.rle'):
        return rle_decompress(raw)
    return raw                                    # assume it's already a .dat

def extract_named_resources(data: bytes, outdir: str) -> int:
    """Write every named resource under outdir, mirroring its internal path.
    Repeated identical names get a _NN suffix. Returns the count written."""
    resources, _ = parse_ffdat(data)
    written = 0; seen = {}
    for res in resources:
        if not res.dataReads:
            continue
        blob = rebuild(data, res)
        safe = res.name.replace('\\', '/').lstrip('/')   # normalise separators
        dest = os.path.join(outdir, *safe.split('/'))
        os.makedirs(os.path.dirname(dest) or outdir, exist_ok=True)
        if safe in seen:
            seen[safe] += 1
            root, ext = os.path.splitext(dest)
            dest = f"{root}_{seen[safe]:02d}{ext}"
        else:
            seen[safe] = 0
        with open(dest, 'wb') as fh:
            fh.write(blob)
        written += 1
    return written

def extract_object_pack(data: bytes, outdir: str):
    """Write the object pack into outdir/_objectpack/{models,anims,helpers}.
    Returns a Counter keyed by sub-folder."""
    import collections
    items = parse_object_pack(data)
    kinds = collections.Counter()
    if not items:
        return kinds
    root = os.path.join(outdir, '_objectpack')
    for it in items:
        if   it['type'] == 0x10: sub, ext = 'models',  '.dff'     # RW Clump
        elif it['type'] == 0x1B: sub, ext = 'anims',   '.anm'     # RW Animation
        else:                    sub, ext = 'helpers', '.chunk'   # custom 0x1F466 etc.
        kinds[sub] += 1
        base = it['name'].replace('\\', '/').split('/')[-1]
        if not base.lower().endswith(ext):
            base += ext
        folder = os.path.join(root, sub)
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, base)
        i = 1
        while os.path.exists(dest):
            stem, e = os.path.splitext(os.path.join(folder, base))
            dest = f"{stem}_{i:02d}{e}"; i += 1
        with open(dest, 'wb') as fh:
            fh.write(it['blob'])
    return kinds

# ---------------------------------------------------------------------------
#  6) Driver
# ---------------------------------------------------------------------------
def process_archive(path: str, decompress_only: bool, force: bool):
    src = os.path.abspath(path)
    if not os.path.isfile(src):
        print(f"[!] not a file: {path}"); return
    srcdir = os.path.dirname(src)
    stem = os.path.splitext(os.path.basename(src))[0]
    label = os.path.basename(src)

    try:
        data = load_any(src)
    except Exception as e:
        print(f"[!] {label}: failed to load ({e})"); return

    # ---- decompress-only: unwrap the RLE to the raw .dat stream ----
    if decompress_only:
        dst = os.path.join(srcdir, stem + '.dat')
        if os.path.abspath(dst) == src:
            print(f"[=] {label}: already a decompressed .dat, nothing to do."); return
        if os.path.exists(dst) and not force:
            print(f"[!] {label}: {os.path.basename(dst)} exists (use --force). Skipping."); return
        with open(dst, 'wb') as fh:
            fh.write(data)
        print(f"[+] {label}: decompressed {len(data):,} bytes -> {dst}")
        return

    # ---- default: full extraction next to the source ----
    outdir = os.path.join(srcdir, f"Daredevil_{stem}_Extracted")
    if os.path.exists(outdir):
        if not force:
            print(f"[!] {label}: {os.path.basename(outdir)} exists (use --force). Skipping."); return
        shutil.rmtree(outdir)
    os.makedirs(outdir, exist_ok=True)

    try:
        named = extract_named_resources(data, outdir)
        kinds = extract_object_pack(data, outdir)
    except Exception as e:
        print(f"[!] {label}: extraction error ({e})"); return

    packTotal = sum(kinds.values())
    print(f"[+] {label}: decompressed {len(data):,} bytes")
    print(f"      named resources : {named}")
    if packTotal:
        detail = ', '.join(f"{v} {k}" for k, v in
                           sorted(kinds.items(), key=lambda kv: -kv[1]))
        print(f"      object pack     : {packTotal} items ({detail})")
    print(f"      -> {outdir}")

def _maybe_pause(no_pause: bool):
    """Keep the console open when the script was launched by dragging files onto
    it on Windows (otherwise the window closes before the summary is readable)."""
    if no_pause or os.name != 'nt':
        return
    try:
        if sys.stdin and sys.stdin.isatty():
            input("\nDone. Press Enter to close...")
    except (EOFError, KeyboardInterrupt):
        pass

def main():
    ap = argparse.ArgumentParser(
        description="Daredevil: Man Without Fear (PS2 prototype) .RLE extractor. "
                    "Drag one or more .RLE files onto this script to extract them.")
    ap.add_argument('archives', nargs='+', metavar='FILE',
                    help='one or more .RLE archives (or already-decompressed .dat)')
    ap.add_argument('-d', '--decompress', action='store_true',
                    help='only unwrap the RLE to <stem>.dat (skip extraction)')
    ap.add_argument('-f', '--force', action='store_true',
                    help='overwrite an existing output folder/file')
    ap.add_argument('--no-pause', action='store_true',
                    help="don't wait for a keypress on exit (Windows drag-drop)")
    args = ap.parse_args()

    try:
        for path in args.archives:
            process_archive(path, args.decompress, args.force)
    finally:
        _maybe_pause(args.no_pause)

if __name__ == '__main__':
    main()
