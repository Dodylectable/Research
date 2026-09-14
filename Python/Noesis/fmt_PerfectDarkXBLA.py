#--------------------------------------------------------------------------------------------------------------
#--- Perfect Dark Remastered "PackedSegFile" and "Textures.raw" plugin for Rich Whitehouse's Noesis
#
#      File: fmt_PerfectDarkXBLA.py
#    Author: Dodylectable
#   Version: 2.0
#   Purpose: To extract files from Perfect Dark Remastered (XBLA Port by 4J Studios)
#   Credits: kholdfuzion, shalashaka, tjoener, neptuwunium
#      Note: You have to rename "PackedSegFile" archive and give it ".psf" at the end so Noesis can see it!
#   History:
#--------------------------------------------------------------------------------------------------------------

from inc_noesis import *
import struct

# ----------------------------------------------------------------------
# Options
# ----------------------------------------------------------------------

# The X360 stores textures top-down (same as DDS) so False is a byte-accurate export.
FLIP_IMAGES_VERTICALLY = True

# Extract files even when the segment/texture entry has no data stored, This keeps seg_NNNN indices contiguous on disk.
EXPORT_EMPTY_ENTRIES = True

# Print a per-texture line describing the decoded GPU state, Not recommended to enable this if you're just extracting.
VERBOSE = False

# Dump the exact decompressed data alongside each DDS: Headerless, still tiled or linear as the console stores it with the mip chain attached.
# Only useful when you want the bytes themselves rather than a PC-readable image with a rebuilt header.
EXPORT_RAW_PAYLOADS = False

# Print a summary of anything that didn't match the expected layout. (Size mismatches, Unknown formats, Linear surfaces, NPOT flip inaccuracy)
REPORT_ANOMALIES = True

# ----------------------
# Console GPU Constants
# ----------------------
# GPUTEXTURE_FETCH_CONSTANT: 6 dwords, big-endian.
# Only the fields needed here are decoded; dwords 3-5 are sampler / LOD / mip-address state that the offline data we don't need.
#   dword 0: Type:2 | SignXYZW:8 | ClampXYZ:9 | SignedRepeat:1 | unused:3 | Pitch:9 | Tiled:1
#   dword 1: DataFormat:6 | Endian:2 | RequestSize:2 | Stacked:1 | ClampPolicy:1 | BaseAddress:20
#   dword 2: (2D) Width:13 | Height:13 | ...
#
# Pitch is the surface pitch in units of 32 blocks (for compressed formats) or 32 texels (for uncompressed), i.e. alignedWidthInBlocks = Pitch * 32.

GPU_ENDIAN_NONE = 0
GPU_ENDIAN_8IN16 = 1
GPU_ENDIAN_8IN32 = 2
GPU_ENDIAN_16IN32 = 3

# dataFormat -> (name, bytes per block, block edge in texels, dds fourcc or None, bitcount, rMask, gMask, bMask, aMask)
FORMAT_TABLE = {
    2:  ("8",        1, 1, None,   8,  0x000000FF, 0x00000000, 0x00000000, 0x00000000),
    3:  ("1_5_5_5",  2, 1, None,   16, 0x00007C00, 0x000003E0, 0x0000001F, 0x00008000),
    4:  ("5_6_5",    2, 1, None,   16, 0x0000F800, 0x000007E0, 0x0000001F, 0x00000000),
    6:  ("8_8_8_8",  4, 1, None,   32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000),
    10: ("8_8",      2, 1, None,   16, 0x000000FF, 0x00000000, 0x00000000, 0x0000FF00),
    15: ("4_4_4_4",  2, 1, None,   16, 0x00000F00, 0x000000F0, 0x0000000F, 0x0000F000),
    18: ("DXT1",     8, 4, b"DXT1", 0, 0, 0, 0, 0),
    19: ("DXT3",    16, 4, b"DXT3", 0, 0, 0, 0, 0),
    20: ("DXT5",    16, 4, b"DXT5", 0, 0, 0, 0, 0),
}

# The raw 32-bit values the archive actually contains kept only so old notes still make sense: 82 = DXT1|8in16, 83 = DXT3|8in16, 84 = DXT5|8in16, 134 = 8_8_8_8|8in32.
LEGACY_FORMAT_IDS = {82: 18, 83: 19, 84: 20, 134: 6}

def registerNoesisTypes():
    handle = noesis.register("Perfect Dark XBLA 'PackedSegFile'", ".psf")
    noesis.setHandlerTypeCheck(handle, pdArchiveCheck)
    noesis.setHandlerExtractArc(handle, pdPSFArchive)

    handle = noesis.register("Perfect Dark XBLA 'Textures.raw'", ".raw")
    noesis.setHandlerTypeCheck(handle, pdArchiveCheck)
    noesis.setHandlerExtractArc(handle, pdTexturesArchive)

    noesis.logPopup()
    return 1


#-----------------------------------------------------------------------------
#---------------
# Format Checks
#---------------

def pdArchiveCheck(data):
    fileName = rapi.getLocalFileName(rapi.getInputName()).lower()
    if "packedsegfile" in fileName or "textures.raw" in fileName:
        return 1
    return 0

#-----------------------------------------------------------------------------
#---------------
# Compression
#---------------

def lzx_decompression_wrapper(compressed_data, uncompressed_size):
    """4J Studios store everything as XMemCompress (LZX with a 32KB window). A handful of blobs in the wild carry a 4-byte length prefix hence the offset-4 retries. Returns None on failure so callers can decide whether to fall back to the raw bytes."""
    if not compressed_data or uncompressed_size <= 0:
        return None

    candidates = []

    try: candidates.append(rapi.decompXMemLZX(compressed_data, uncompressed_size))
    except Exception: pass

    for w in (16, 15, 17):
        try: candidates.append(rapi.decompLZX(compressed_data, uncompressed_size, w))
        except Exception: pass

    # XMemCompress frames chunks as (0xFF, ushort uncompressed, ushort compressed) - A 5-byte header. Some wrappers want it stripped, some do it themselves, so try both skips.
    for skip in (4, 5):
        if len(compressed_data) > skip:
            try: candidates.append(rapi.decompXMemLZX(compressed_data[skip:], uncompressed_size))
            except Exception: pass
            try: candidates.append(rapi.decompLZX(compressed_data[skip:], uncompressed_size, 16))
            except Exception: pass

    # Prefer an exact-length result. A short result usually means the window guess was wrong and the decoder bailed early which would silently truncate the texture.
    best = None
    for res in candidates:
        if not res: continue
        if len(res) == uncompressed_size: return res
        if best is None or len(res) > len(best): best = res

    if best is None: lzx_diagnose(compressed_data, uncompressed_size)
    return best

LZX_DIAGNOSIS_DONE = []

def lzx_diagnose(compressed_data, uncompressed_size):
    """Print why the first decompression failed, Swallowing these exceptions is what made a total failure look like the tool did nothing."""
    if LZX_DIAGNOSIS_DONE: return
    LZX_DIAGNOSIS_DONE.append(True)

    print("[LZX] First decompression failure, Diagnosing....")
    print("[LZX]   rapi.decompXMemLZX available: %s" % hasattr(rapi, "decompXMemLZX"))
    print("[LZX]   rapi.decompLZX available    : %s" % hasattr(rapi, "decompLZX"))
    print("[LZX]   input %d bytes, expected output %d" % (len(compressed_data), uncompressed_size))
    print("[LZX]   header: %s" % " ".join("%02X" % b for b in compressed_data[:16]))

    attempts = (
        ("decompXMemLZX(raw)", lambda: rapi.decompXMemLZX(compressed_data, uncompressed_size)),
        ("decompXMemLZX(+5)",  lambda: rapi.decompXMemLZX(compressed_data[5:], uncompressed_size)),
        ("decompLZX(raw, 16)", lambda: rapi.decompLZX(compressed_data, uncompressed_size, 16)),
    )
    for label, fn in attempts:
        try:
            res = fn()
            print("[LZX]   %-20s -> %s" % (label, ("%d bytes" % len(res)) if res else "None"))
        except Exception as e: print("[LZX]   %-20s -> %s: %s" % (label, type(e).__name__, e))


#-----------------------------------------------------------------------------
#-----------------
# Xbox 360 Tiling
#-----------------
# A tiled 2D surface is built from 32x32-block macro tiles laid out row-major across a pitch that's aligned up to a multiple of 32 blocks, Inside a tile the blocks are shuffled by the micro-tile swizzle below, The two functions map a linear index in the TILED buffer to the XY block coordinate it holds; Verified bijective over the full aligned surface for texelPitch 1/2/4/8/16.

def log2_bpp(texel_pitch):
    # Branchless log2 for the powers of two we care about (1, 2, 4, 8, 16). Same trick the original XGAddress helpers use.
    return (texel_pitch >> 2) + ((texel_pitch >> 1) >> (texel_pitch >> 2))

def xg_address_2d_tiled_x(offset, width_blocks, texel_pitch):
    aligned_width = (width_blocks + 31) & ~31
    lb = log2_bpp(texel_pitch)
    ob = offset << lb
    ot = ((ob & ~4095) >> 3) + ((ob & 1792) >> 2) + (ob & 63)
    om = ot >> (7 + lb)
    macro_x = (om % (aligned_width >> 5)) << 2
    tile = (((ot >> (5 + lb)) & 2) + (ob >> 6)) & 3
    macro = (macro_x + tile) << 3
    micro = ((((ot >> 1) & ~15) + (ot & 15)) & ((texel_pitch << 3) - 1)) >> lb
    return macro + micro

def xg_address_2d_tiled_y(offset, width_blocks, texel_pitch):
    aligned_width = (width_blocks + 31) & ~31
    lb = log2_bpp(texel_pitch)
    ob = offset << lb
    ot = ((ob & ~4095) >> 3) + ((ob & 1792) >> 2) + (ob & 63)
    om = ot >> (7 + lb)
    macro_y = (om // (aligned_width >> 5)) << 2
    tile = ((ot >> (6 + lb)) & 1) + (((ob & 2048) >> 10) & 2)
    macro = (macro_y + tile) << 3
    micro = (((ot & (((texel_pitch << 6) - 1) & ~31)) + ((ot & 15) << 1)) >> (3 + lb)) & ~1
    return macro + micro + ((ot & 16) >> 4)

INTRA_TILE_CACHE = {}

def intra_tile_inverse(texel_pitch):
    """Local (dX, dY) inside a 32x32 macro tile -> index within that tile.

    Verified identical for every macro tile at texel pitches 4, 8 and 16 which covers every format in the archive. Pitches 1 and 2 pack their micro tiles differently per tile so they take the general path below."""
    t = INTRA_TILE_CACHE.get(texel_pitch)
    if t is None:
        t = [0] * 1024
        for k in range(1024):
            dx = xg_address_2d_tiled_x(k, 32, texel_pitch) & 31
            dy = xg_address_2d_tiled_y(k, 32, texel_pitch) & 31
            t[(dy << 5) + dx] = k
        INTRA_TILE_CACHE[texel_pitch] = t
    return t

UNTILE_LUT_CACHE = {}

def build_untile_lut(block_width, block_height, texel_pitch, aligned_width=None):
    """Return a list of length block_width * block_height mapping each destination (linear, cropped) block index to its source block index in the tiled buffer.

    Cached because the archive reuses a small set of dimensions across thousands of textures; Building the LUT is O(alignedW * alignedH) while applying it is O(w * h)."""
    if aligned_width is None: aligned_width = (block_width + 31) & ~31

    key = (block_width, block_height, texel_pitch, aligned_width)
    lut = UNTILE_LUT_CACHE.get(key)
    if lut is not None: return lut

    aligned_height = (block_height + 31) & ~31
    lut = [0] * (block_width * block_height)

    if texel_pitch >= 4:
        # Fast path: macro tiles are row-major and the swizzle inside one is tile-invariant so the LUT composes from a 1024-entry table instead of walking the whole padded surface, On the retail archive this is the difference between ~8M address evaluations and none.
        intra = intra_tile_inverse(texel_pitch)
        tiles_per_row = aligned_width >> 5
        for y in range(block_height):
            tile_row = (y >> 5) * tiles_per_row
            row_base = (y & 31) << 5
            out_base = y * block_width
            for x in range(block_width):
                lut[out_base + x] = ((tile_row + (x >> 5)) << 10) + intra[row_base + (x & 31)]
    else:
        for off in range(aligned_width * aligned_height):
            x = xg_address_2d_tiled_x(off, aligned_width, texel_pitch)
            y = xg_address_2d_tiled_y(off, aligned_width, texel_pitch)
            if x < block_width and y < block_height: lut[y * block_width + x] = off

    UNTILE_LUT_CACHE[key] = lut
    return lut

def untile_surface(data, block_width, block_height, texel_pitch, aligned_width=None):
    """Untile and crop in one pass. Returns tightly packed linear block data."""
    if aligned_width is None: aligned_width = (block_width + 31) & ~31
    aligned_height = (block_height + 31) & ~31

    needed = aligned_width * aligned_height * texel_pitch
    if len(data) < needed: # Never index past the buffer: A short surface means our size model is wrong for this entry.
        return None

    lut = build_untile_lut(block_width, block_height, texel_pitch, aligned_width)
    return b"".join([data[o * texel_pitch:(o + 1) * texel_pitch] for o in lut])

def deswizzle_linear(data, block_width, block_height, texel_pitch, aligned_width):
    """Untiled surfaces can still carry a padded pitch. Strip it."""
    src_pitch = aligned_width * texel_pitch
    dst_pitch = block_width * texel_pitch
    if src_pitch == dst_pitch: return data[:dst_pitch * block_height]
    if len(data) < src_pitch * block_height: return None
    return b"".join([data[y * src_pitch:y * src_pitch + dst_pitch] for y in range(block_height)])

#-----------------------------------------------------------------------------
#-------------------
# Endian Conversion
#-------------------

def swap_endian(data, swap_size):
    """The X360 stores texels pre-swizzled for big-endian fetch, swap_size comes from the fetch constant's Endian field so we never have to guess per format."""
    if not data or swap_size <= 1: return data

    rem = len(data) % swap_size
    if rem: data = data + b"\x00" * (swap_size - rem)

    try:
        swapped = rapi.swapEndianArray(data, swap_size)
        if swapped and len(swapped) == len(data): return swapped
    except Exception: pass

    b = bytearray(data)
    if swap_size == 2: b[0::2], b[1::2] = b[1::2], b[0::2]
    elif swap_size == 4: b[0::4], b[1::4], b[2::4], b[3::4] = b[3::4], b[2::4], b[1::4], b[0::4]
    return bytes(b)


def endian_swap_width(endian_field, texel_pitch):
    if endian_field == GPU_ENDIAN_8IN16: return 2
    if endian_field == GPU_ENDIAN_8IN32: return 4
    if endian_field == GPU_ENDIAN_16IN32: return 4 # 16in32 swaps halfwords and not bytes. Rare; handled separately by the caller.
    return 1

def swap_16in32(data):
    if len(data) % 4: data = data + b"\x00" * (4 - len(data) % 4)
    b = bytearray(data)
    b[0::4], b[1::4], b[2::4], b[3::4] = b[2::4], b[3::4], b[0::4], b[1::4]
    return bytes(b)

#-----------------------------------------------------------------------------
#---------------
# Vertical Flip
#---------------

def flip_blocks_vertically(data, block_width, block_height, data_format):
    """Flip a block-compressed surface by reversing block rows and flipping the texel rows inside each block, Exact only when the real height is a multiple of 4; The caller warns otherwise (block-level flipping moves the padding rows to the top of the image)."""
    if data_format == 18: block_size = 8
    elif data_format in (19, 20): block_size = 16
    else: return data

    out = bytearray(len(data))
    row_bytes = block_width * block_size

    for src_y in range(block_height):
        dst_y = block_height - 1 - src_y
        src_row = data[src_y * row_bytes:(src_y + 1) * row_bytes]
        dst_base = dst_y * row_bytes

        for x in range(block_width):
            b = src_row[x * block_size:(x + 1) * block_size]
            o = dst_base + x * block_size

            if data_format == 18: # DXT1: Two 16-bit endpoints then 4 bytes of 2-bit index rows.
                out[o:o + 4] = b[0:4]
                out[o + 4:o + 8] = bytes((b[7], b[6], b[5], b[4]))

            elif data_format == 19: # DXT3: 4 rows of 4-bit explicit alpha (2 bytes per row) then a DXT1 color block.
                out[o:o + 8] = bytes((b[6], b[7], b[4], b[5], b[2], b[3], b[0], b[1]))
                out[o + 8:o + 12] = b[8:12]
                out[o + 12:o + 16] = bytes((b[15], b[14], b[13], b[12]))

            else: # DXT5: Two alpha endpoints then 48 bits of 3-bit indices (12 bits per row).
                out[o:o + 2] = b[0:2]
                i = int.from_bytes(b[2:8], "little")
                fi = (((i & 0xFFF) << 36) | (((i >> 12) & 0xFFF) << 24) | (((i >> 24) & 0xFFF) << 12) | ((i >> 36) & 0xFFF))
                out[o + 2:o + 8] = fi.to_bytes(6, "little")
                out[o + 8:o + 12] = b[8:12]
                out[o + 12:o + 16] = bytes((b[15], b[14], b[13], b[12]))

    return bytes(out)

def flip_rows_vertically(data, width, height, bytes_per_texel):
    pitch = width * bytes_per_texel
    if len(data) < pitch * height: return data
    return b"".join([data[y * pitch:(y + 1) * pitch] for y in range(height - 1, -1, -1)])

#-----------------------------------------------------------------------------
#---------------
# DDS
#---------------

DDSD_CAPS        = 0x00000001
DDSD_HEIGHT      = 0x00000002
DDSD_WIDTH       = 0x00000004
DDSD_PITCH       = 0x00000008
DDSD_PIXELFORMAT = 0x00001000
DDSD_LINEARSIZE  = 0x00080000

DDPF_ALPHAPIXELS = 0x00000001
DDPF_FOURCC      = 0x00000004
DDPF_RGB         = 0x00000040
DDPF_LUMINANCE   = 0x00020000

DDSCAPS_TEXTURE  = 0x00001000

def build_dds_header(width, height, data_size, format_entry):
    name, block_bytes, block_edge, fourcc, bitcount, rmask, gmask, bmask, amask = format_entry

    header = bytearray(128)
    flags = DDSD_CAPS | DDSD_HEIGHT | DDSD_WIDTH | DDSD_PIXELFORMAT

    if fourcc:
        flags |= DDSD_LINEARSIZE
        pitch_or_linear = data_size
        pf_flags = DDPF_FOURCC
        pf_fourcc = fourcc
    else:
        flags |= DDSD_PITCH
        pitch_or_linear = width * block_bytes
        pf_fourcc = b"\x00\x00\x00\x00"
        if bitcount == 8 and amask == 0: pf_flags = DDPF_LUMINANCE
        elif rmask == 0 and gmask == 0 and bmask == 0: pf_flags = DDPF_LUMINANCE | DDPF_ALPHAPIXELS
        else: pf_flags = DDPF_RGB | (DDPF_ALPHAPIXELS if amask else 0)

    struct.pack_into("<4sIIIIIII", header, 0, b"DDS ", 124, flags, height, width, pitch_or_linear, 1, 1)
    struct.pack_into("<II4sIIIII", header, 76, 32, pf_flags, pf_fourcc, bitcount, rmask, gmask, bmask, amask)
    struct.pack_into("<I", header, 108, DDSCAPS_TEXTURE)
    return bytes(header)

#-----------------------------------------------------------------------------
#--------------------------------------
# D3DTexture / Fetch Constant Decoding
#--------------------------------------

class TextureState(object):
    """Everything needed to lay out (or re-lay-out) one surface."""
    __slots__ = ("data_format", "endian", "tiled", "raw_tiled_bit", "pitch_texels", "gpu_width", "gpu_height", "width", "height", "block_width", "block_height", "aligned_width", "texel_pitch", "format_entry", "tiled_size", "linear_size", "mip0_size", "max_mip_level", "packed_mips", "mip_address", "known")

def align_up(value, alignment): return (value + alignment - 1) & ~(alignment - 1)

def decode_fetch_constant(tex2_dwords, width_hint, height_hint):
    """tex2_dwords is the 13-dword D3DTexture block. The fetch constant occupies dwords 7..12 (file offsets 0x1C..0x33)."""
    st = TextureState()

    dw0 = tex2_dwords[7]
    dw1 = tex2_dwords[8]
    dw2 = tex2_dwords[9]
    dw4 = tex2_dwords[11]
    dw5 = tex2_dwords[12]

    # Bit 31 is the tiled flag: In this archive it's set on all 8_8_8_8 entries and clear on all DXT entries: 4J Studios authored every uncompressed surface tiled and every block compressed surface linear. The mistake was thinking the bit being meaningless as reading DXT through the untiler scrambles it completely.
    st.raw_tiled_bit = bool((dw0 >> 31) & 1)

    # Pitch counts 32-TEXEL units so it must be divided by the block edge to get blocks.
    st.pitch_texels = ((dw0 >> 22) & 0x1FF) * 32

    st.data_format   = dw1 & 0x3F
    st.endian        = (dw1 >> 6) & 3
    st.gpu_width     = (dw2 & 0x1FFF) + 1
    st.gpu_height    = ((dw2 >> 13) & 0x1FFF) + 1
    st.max_mip_level = (dw4 >> 6) & 0xF
    st.packed_mips   = bool((dw5 >> 11) & 1)
    st.mip_address   = (dw5 >> 12) * 4096

    # The fetch constant agrees with the segment table on all 5747 entries so either source works; The constant is preferred because it's the one the GPU actually reads.
    if st.gpu_width > 1 and st.gpu_height > 1: st.width, st.height = st.gpu_width, st.gpu_height
    else: st.width, st.height = width_hint, height_hint

    format_entry = FORMAT_TABLE.get(st.data_format)
    st.known = format_entry is not None
    if not st.known: format_entry = ("UNKNOWN_%d" % st.data_format, 4, 1, None, 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)

    st.format_entry = format_entry
    block_bytes, block_edge = format_entry[1], format_entry[2]

    st.texel_pitch  = block_bytes
    st.block_width  = align_up(st.width, block_edge) // block_edge
    st.block_height = align_up(st.height, block_edge) // block_edge

    aligned = st.pitch_texels // block_edge if st.pitch_texels else 0
    if aligned < st.block_width: aligned = align_up(st.block_width, 32)
    st.aligned_width = aligned

    # A tiled surface pads BOTH dimensions to 32 blocks; a linear one pads only the pitch.
    st.tiled_size  = st.aligned_width * align_up(st.block_height, 32) * st.texel_pitch
    st.linear_size = st.aligned_width * st.block_height * st.texel_pitch

    st.tiled     = st.raw_tiled_bit
    st.mip0_size = st.tiled_size if st.tiled else st.linear_size
    return st

def resolve_layout(st, payload_bytes):
    """Confirm the data's big enough for the layout the header declares.

    Note that a linear surface's ALLOCATION may still be height-padded because some entries are weird; One is a 256x192 DXT1 texture that has the MipAddress sitting at 32768 while its actual pixel content is the first 24576 bytes in plain row order, The padding lives after the image so row addressing is unaffected and only mip0_size bytes are ever read."""
    st.tiled     = st.raw_tiled_bit
    st.mip0_size = st.tiled_size if st.tiled else st.linear_size
    return payload_bytes >= st.mip0_size

def decode_texture_payload(data, st, anomalies, index):
    """Tiled/Padded GPU Surface -> Tightly packed and linear DDS image."""
    # Everything past mip 0 is the mip chain; The archive stores the full pyramid.
    data = data[:st.mip0_size]

    if st.tiled:
        out = untile_surface(data, st.block_width, st.block_height, st.texel_pitch, st.aligned_width)
        if out is None:
            anomalies.append("tex %d: %dx%d %s needs %d tiled bytes, entry only has %d" % (index, st.width, st.height, st.format_entry[0], st.tiled_size, len(data)))
            return None
    else:
        out = deswizzle_linear(data, st.block_width, st.block_height, st.texel_pitch, st.aligned_width)
        if out is None:
            anomalies.append("tex %d: %dx%d %s linear surface short (%d bytes)" % (index, st.width, st.height, st.format_entry[0], len(data)))
            return None

    if st.endian == GPU_ENDIAN_16IN32: out = swap_16in32(out)
    else:
        sw = endian_swap_width(st.endian, st.texel_pitch)
        if sw > 1: out = swap_endian(out, sw)

    if FLIP_IMAGES_VERTICALLY:
        block_edge = st.format_entry[2]
        if block_edge == 4:
            if st.height % 4: anomalies.append("Texture %d: Height %d isn't a multiple of 4, Block flip is " "off by %d rows" % (index, st.height, 4 - (st.height % 4)))
            out = flip_blocks_vertically(out, st.block_width, st.block_height, st.data_format)
        else: out = flip_rows_vertically(out, st.width, st.height, st.texel_pitch)

    return out

#-----------------------------------------------------------------------------
#---------------
# PackedSegFile
#---------------

SEG_ENTRY_SIZE = 16

def pdPSFArchive(fileName, fileLen, justChecking):
    if justChecking:
        return 1

    with open(fileName, "rb") as f:
        raw = f.read()

    if len(raw) < 4:
        print("[PackedSegFile] File too small.")
        return 0

    file_count = struct.unpack_from(">I", raw, 0)[0]
    table_bytes = 4 + file_count * SEG_ENTRY_SIZE
    if table_bytes > len(raw):
        print("[PackedSegFile] Entry count %d does not fit the file. Aborting." % file_count)
        return 0

    print("[PackedSegFile] %d entries." % file_count)

    written = 0
    empty = 0
    failed = 0

    for i in range(file_count): # size = real (decompressed) length. size_on_disk = LZX length, 0 means stored raw.
        offset, size, size_on_disk, parent = struct.unpack_from(">3Ii", raw, 4 + i * SEG_ENTRY_SIZE)

        read_len = size_on_disk if size_on_disk > 0 else size
        out_data = b""

        if read_len > 0:
            if offset < len(raw) and offset + read_len <= len(raw):
                blob = raw[offset:offset + read_len]
                if size_on_disk == 0: out_data = blob
                else:
                    dec = lzx_decompression_wrapper(blob, size)
                    if dec is not None and len(dec) == size: out_data = dec
                    elif dec is not None:
                        print("[PackedSegFile] Warning: seg %d decompressed to %d of %d bytes." % (i, len(dec), size))
                        out_data = dec
                        failed += 1
                    else:
                        print("[PackedSegFile] Warning: seg %d failed LZX. Writing raw compressed data." % i)
                        out_data = blob
                        failed += 1
            else:
                print("[PackedSegFile] Warning: seg %d offset 0x%08X out of bounds." % (i, offset))
                failed += 1

        if not out_data:
            empty += 1
            if not EXPORT_EMPTY_ENTRIES: continue

        rapi.exportArchiveFile("seg_%04d_parent_%d.bin" % (i, parent), out_data)
        written += 1

    print("[PackedSegFile] Wrote %d files (%d Empty, %d Problematic)." % (written, empty, failed))
    return 1


#-----------------------------------------------------------------------------
#---------------
# Textures.raw
#---------------

TEX_ENTRY_SIZE = 52  # 13 uints
TEX_D3D_SIZE   = 52  # 13 uints

def parse_textures_archive(raw):
    """Returns (file_count, entries, tex2, payload_base)."""
    file_count = struct.unpack_from(">I", raw, 0)[0]

    need = 4 + file_count * (TEX_ENTRY_SIZE + TEX_D3D_SIZE)
    if need > len(raw): raise ValueError("entry count %d does not fit the file" % file_count)

    entries = []
    pos = 4
    for _ in range(file_count):
        entries.append(list(struct.unpack_from(">13I", raw, pos)))
        pos += TEX_ENTRY_SIZE

    tex2 = []
    for _ in range(file_count):
        tex2.append(list(struct.unpack_from(">13I", raw, pos)))
        pos += TEX_D3D_SIZE

    return file_count, entries, tex2, pos

def texture_blob(raw, entry, payload_base, index):
    """Resolve one entry's bytes, decompressing if needed. Offsets are relative to the end of
    the two tables; a couple of tools in the wild have written absolute offsets, so fall back."""
    size = entry[5]
    size_on_disk = entry[6]
    read_len = size_on_disk if size_on_disk > 0 else size
    if read_len <= 0: return b""

    abs_off = payload_base + entry[0]
    if abs_off + read_len > len(raw):
        if entry[0] + read_len <= len(raw): abs_off = entry[0]
        else:
            print("[Textures.raw] tex %d: offset out of bounds, skipping." % index)
            return None

    blob = raw[abs_off:abs_off + read_len]
    if size_on_disk == 0:
        return blob

    dec = lzx_decompression_wrapper(blob, size)
    if dec is None:
        print("[Textures.raw] tex %d: LZX failed." % index)
        return None
    if len(dec) < size:
        print("[Textures.raw] tex %d: short decompress (%d of %d), padding." % (index, len(dec), size))
        dec = dec + b"\x00" * (size - len(dec))
    return dec[:size]

def pdTexturesArchive(fileName, fileLen, justChecking):
    if justChecking:
        return 1

    with open(fileName, "rb") as f:
        raw = f.read()

    try:
        file_count, entries, tex2, payload_base = parse_textures_archive(raw)
    except (ValueError, struct.error) as e:
        print("[Textures.raw] Cannot parse: %s" % e)
        return 0

    print("[Textures.raw] %d Textures, Image data starts at 0x%08X." % (file_count, payload_base))

    anomalies = []
    exported = 0
    skipped = 0

    for i in range(file_count):
        entry = entries[i]
        st = decode_fetch_constant(tex2[i], entry[1] or entry[3], entry[2] or entry[4])

        if st.width <= 0 or st.height <= 0:
            skipped += 1
            continue

        data = texture_blob(raw, entry, payload_base, i)
        if data is None:
            skipped += 1
            continue
        if not data:
            skipped += 1
            continue

        if not st.known:
            anomalies.append("tex %d: unknown GPU format %d" % (i, st.data_format))

        if not resolve_layout(st, len(data)):
            anomalies.append("Texture %d: %dx%d %s declares %s but the data is only %d bytes, ""mip 0 needs %d" % (i, st.width, st.height, st.format_entry[0], "tiled" if st.tiled else "linear", len(data), st.mip0_size))

        if VERBOSE:
            print("  Texture %04d  %4dx%-4d %-8s %-6s Blocks: %dx%d Aligned: %d Mip0: %d Data=%d ""(mips=%d, maxlvl=%d)" % (i, st.width, st.height, st.format_entry[0], "tiled" if st.tiled else "linear", st.block_width, st.block_height, st.aligned_width, st.mip0_size, len(data), len(data) - st.mip0_size, st.max_mip_level))

        body = decode_texture_payload(data, st, anomalies, i)
        if body is None:
            skipped += 1
            continue

        dds = build_dds_header(st.width, st.height, len(body), st.format_entry) + body
        parent = entry[7] if entry[7] < 0x80000000 else entry[7] - 0x100000000

        stem = "tex_%04d_%s_%dx%d_parent_%d" % (i, st.format_entry[0], st.width, st.height, parent)
        rapi.exportArchiveFile(stem + ".dds", dds)
        if EXPORT_RAW_PAYLOADS: rapi.exportArchiveFile(stem + ".bin", data)
        exported += 1

    print("[Textures.raw] Exported %d, skipped %d." % (exported, skipped))

    if REPORT_ANOMALIES and anomalies:
        print("[Textures.raw] %d anomalies:" % len(anomalies))
        for line in anomalies[:120]:
            print("   " + line)
        if len(anomalies) > 120: print("   ... %d more" % (len(anomalies) - 120))

    return 1
