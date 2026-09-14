# ---------------------------------------------------------------------------------------------------
# Perfect Dark (Xbox 360 Remastered) Model Import Script
# Supports rigged and static models
#
# v2.0 changes vs v1.0
#   * "assetType" is a float32 draw distance, not a type enum. Layout is now decided by
#     boneCount and by a stride derived from the header offsets.
#   * Skeleton is a 3x4 ROW-MAJOR inverse bind matrix, not four VEC3F rows. This is why
#     the bones were landing in the wrong place.
#   * Bone weights are two float32s with an implicit third (1 - w0 - w1), not four bytes.
#   * Bone indices are RAW. The x3 packing from Perfect Dark Zero does not apply here.
#   * Vertex colours decoded (ARGB, monochrome - baked AO).
#   * Submesh->material mapping made resilient to Blender dropping faces.
#
# Open this in Blender's scripting tab then run it depending on the configurations you've set
# ---------------------------------------------------------------------------------------------------

import os, bpy, struct, mathutils

# --- CONFIGURATION -----------------------------------------------------------------------------

# Set to "FILE" for a single model or "FOLDER" for batch processing
IMPORT_MODE = "FOLDER"
# IMPORT_MODE = "FILE"

# Point this to either a specific .bin file or the extracted folder
TARGET_PATH = r"D:\noesisv4442\imperfect light\PackedSegFile_files"
# TARGET_PATH = r"D:\noesisv4442\imperfect light\PackedSegFile_files\seg_2370_parent_4294967295.bin"

# The game is Y-up; Blender is Z-up. Applied as an object-level transform so the raw
# bind data on disk is never mutated - clear the object rotation if you want it back.
CONVERT_Y_UP_TO_Z_UP = True

# Game units are roughly centimetres (Joanna is ~149 units tall). 0.01 gives you metres.
IMPORT_SCALE = 1.0

# Import the ARGB vertex colour channel. It is monochrome in every sample examined and
# looks like baked ambient occlusion, so it is genuinely useful for reconstructing materials.
IMPORT_VERTEX_COLORS = True

# Discard influences below this weight. The format sorts weights descending, and the third
# influence is frequently 0.0, so this mostly just prunes noise.
MIN_BONE_WEIGHT = 1e-5

# Fallback bone length (game units) when a bone has no inferable child.
DEFAULT_BONE_LENGTH = 5.0

# Half-angle tolerance (as tan) for deciding whether another bone lies on this bone's
# axis. 0.25 is about 14 degrees. Loosening this past ~0.4 starts producing false
# children between the spine and the arm bones.
BONE_AXIS_CONE = 0.25

# Absolute companion to the cone above, as a fraction of the bone cloud's bbox diagonal.
BONE_AXIS_PERP_FRACTION = 0.05

# Character rigs are mirrored, so left-side chains run along local +X and right-side
# chains along local -X. Assuming limbs hang downward in the bind pose resolves which is
# which. Turn this off for non-humanoid rigs (weapons, machinery) where "down" is
# meaningless; bones will then all point along local +X. Cosmetic only - deformation is
# driven entirely by the bind matrices and is unaffected either way.
CHAIN_POINTS_DOWN = True

# --- FORMAT CONSTANTS --------------------------------------------------------------------------

HEADER_SIZE = 0x20
BONE_MATRIX_SIZE = 48          # 12 floats
SUBMESH_ENTRY_SIZE = 12        # 3 uints
STRIDE_SKINNED = 48
STRIDE_STATIC = 36

# Blender bones run along local +Y. The format's limb bones run along local X - but the
# rig is mirrored, so the LEFT-side chains run down +X and the RIGHT-side chains run down
# -X. Both fixes below are proper rotations (det = +1); we pick per bone at build time.
_BONE_AXIS_FIX_POS = mathutils.Matrix((      # Blender +Y -> format +X
    (0.0, 1.0, 0.0, 0.0),
    (-1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
))
_BONE_AXIS_FIX_NEG = mathutils.Matrix((      # Blender +Y -> format -X
    (0.0, -1.0, 0.0, 0.0),
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
))

_Y_UP_TO_Z_UP = mathutils.Matrix.Rotation(1.5707963267948966, 4, 'X')


# --- PARSING -----------------------------------------------------------------------------------

class PDModel(object):
    """Plain data container. Parsing is kept completely free of bpy calls so the format
    logic can be unit-tested or reused outside Blender."""

    __slots__ = ("name", "is_skinned", "draw_distance", "bone_matrices",
                 "submeshes", "submesh_groups", "positions", "uvs", "normals",
                 "colors", "skin", "faces", "face_material")


def _read_header(buf):
    if len(buf) < HEADER_SIZE:
        raise ValueError("file smaller than header")
    return struct.unpack_from('>8I', buf, 0)


def parse_pd_model(buf, name):
    """Parse a Perfect Dark XBLA model segment. Returns a PDModel, or None if the buffer
    is not a model (segment dumps contain textures, audio and script blobs too)."""

    (vertex_count, vertex_offset, face_offset, submesh_count,
     submesh_table_offset, bone_count, draw_distance_raw, group_offset) = _read_header(buf)

    # --- Structural validation. This is the whole gatekeeper, so it has to be strict.
    # The old magic-number check keyed off a float that happens to take four common
    # values; a static mesh authored with a 1000.0 cull distance would have been
    # misparsed as skinned. Validating the offsets is both safer and more general.
    if vertex_count == 0 or submesh_count == 0:
        return None
    if not (HEADER_SIZE <= group_offset < submesh_table_offset < vertex_offset < face_offset <= len(buf)):
        return None
    if (submesh_table_offset - group_offset) % SUBMESH_ENTRY_SIZE:
        return None

    vertex_bytes = face_offset - vertex_offset
    if vertex_bytes % vertex_count:
        return None
    stride = vertex_bytes // vertex_count

    is_skinned = bone_count > 0
    expected_stride = STRIDE_SKINNED if is_skinned else STRIDE_STATIC
    if stride != expected_stride:
        return None

    if is_skinned and group_offset != HEADER_SIZE + bone_count * BONE_MATRIX_SIZE:
        return None
    if submesh_table_offset + submesh_count * SUBMESH_ENTRY_SIZE != vertex_offset:
        return None

    m = PDModel()
    m.name = name
    m.is_skinned = is_skinned
    m.draw_distance = struct.unpack('>f', struct.pack('>I', draw_distance_raw))[0]

    # --- Skeleton: 3x4 row-major inverse bind matrices (world -> bone local).
    m.bone_matrices = []
    for b in range(bone_count):
        f = struct.unpack_from('>12f', buf, HEADER_SIZE + b * BONE_MATRIX_SIZE)
        inv_bind = mathutils.Matrix((
            (f[0], f[1], f[2], f[3]),
            (f[4], f[5], f[6], f[7]),
            (f[8], f[9], f[10], f[11]),
            (0.0, 0.0, 0.0, 1.0),
        ))
        m.bone_matrices.append(inv_bind)

    # --- Submesh group table (the old "vertexRelatedData"). Count is not stored.
    group_count = (submesh_table_offset - group_offset) // SUBMESH_ENTRY_SIZE
    m.submesh_groups = [struct.unpack_from('>3I', buf, group_offset + i * SUBMESH_ENTRY_SIZE)
                        for i in range(group_count)]

    # --- Submesh table
    m.submeshes = []
    for i in range(submesh_count):
        first, count, mat = struct.unpack_from('>3I', buf, submesh_table_offset + i * SUBMESH_ENTRY_SIZE)
        m.submeshes.append({'first': first, 'count': count, 'material': mat})

    total_faces = m.submeshes[-1]['first'] + m.submeshes[-1]['count']
    if face_offset + total_faces * 6 > len(buf):
        return None

    # --- Vertices
    positions = [None] * vertex_count
    uvs = [None] * vertex_count
    normals = [None] * vertex_count
    colors = [None] * vertex_count if IMPORT_VERTEX_COLORS else None
    skin = [None] * vertex_count if is_skinned else None

    for i in range(vertex_count):
        base = vertex_offset + i * stride
        px, py, pz, u, v, nx, ny, nz = struct.unpack_from('>8f', buf, base)
        positions[i] = (px, py, pz)
        uvs[i] = (u, 1.0 - v)          # D3D texel origin is top-left; Blender's is bottom-left
        normals[i] = (nx, ny, nz)

        if colors is not None:
            a, r, g, bl = struct.unpack_from('>4B', buf, base + 32)
            colors[i] = (r / 255.0, g / 255.0, bl / 255.0, a / 255.0)

        if is_skinned:
            w0, w1 = struct.unpack_from('>2f', buf, base + 36)
            i0, i1, i2, _pad = struct.unpack_from('>4B', buf, base + 44)
            # Third weight is implicit. Clamp: float error can push it a hair below zero.
            w2 = 1.0 - w0 - w1
            if w2 < 0.0:
                w2 = 0.0
            influences = []
            for idx, w in ((i0, w0), (i1, w1), (i2, w2)):
                if w > MIN_BONE_WEIGHT and idx < bone_count:
                    influences.append((idx, w))
            skin[i] = influences

    m.positions = positions
    m.uvs = uvs
    m.normals = normals
    m.colors = colors
    m.skin = skin

    # --- Faces. Stored winding is (i0, i1, i2) but the geometric normal opposes the
    # stored vertex normal on 100% of triangles, so emit (i0, i2, i1).
    # Degenerate triangles are dropped here rather than by Blender, so the per-face
    # material array stays index-aligned with mesh.polygons.
    faces = []
    face_material = []
    for si, sm in enumerate(m.submeshes):
        for fi in range(sm['first'], sm['first'] + sm['count']):
            a, b, c = struct.unpack_from('>3H', buf, face_offset + fi * 6)
            if a >= vertex_count or b >= vertex_count or c >= vertex_count:
                continue
            if a == b or b == c or a == c:
                continue
            faces.append((a, c, b))
            face_material.append(si)

    if not faces:
        return None

    m.faces = faces
    m.face_material = face_material
    return m


# --- SKELETON CONSTRUCTION ---------------------------------------------------------------------

def _bone_world_matrices(inv_binds):
    """Invert the bind matrices to get bone -> world transforms."""
    return [ib.inverted() for ib in inv_binds]


def _infer_bone_orientation(world_mats):
    """No hierarchy is stored in the file, so bone length and direction have to be inferred.

    Limb bones run down their chain along local X, but the rig is mirrored: left-side
    chains run along +X and right-side chains along -X. For each bone we cast a ray in
    both directions looking for another bone origin sitting on it - positive projection,
    small perpendicular offset - and take the nearest hit.

    Purely cosmetic. Skinning is driven entirely by the bind matrices, so getting this
    wrong only changes how the armature looks in the viewport, never how it deforms.

    Returns a list of (length, sign) where sign is +1 or -1."""

    origins = [m.translation.copy() for m in world_mats]
    axes = [m.col[0].to_3d().normalized() for m in world_mats]
    count = len(origins)
    result = []

    # A purely proportional cone lets distant, nearly-collinear bones through - the wrist
    # bones sit almost directly above the ankles, so the arm chain would "reach" to the
    # feet. Pairing the cone with an absolute offset budget, scaled to the size of the
    # bone cloud, cleanly separates real chain links from coincidental alignment.
    if count > 1:
        span = [max(o[k] for o in origins) - min(o[k] for o in origins) for k in range(3)]
        diagonal = (span[0] ** 2 + span[1] ** 2 + span[2] ** 2) ** 0.5
    else:
        diagonal = 0.0
    perp_budget = diagonal * BONE_AXIS_PERP_FRACTION if diagonal > 0.0 else float('inf')

    for i in range(count):
        ax = axes[i]

        # Choose which half of the local X axis to point down.
        #
        # A chain link is geometrically identical viewed from either end, so "which bone
        # is the parent" cannot be recovered from positions alone. Instead we lean on the
        # one property the bind pose does give us: limbs hang DOWNWARD in world -Y. Left
        # and right chains use opposite local X signs because the rig is mirrored, and
        # this rule picks the right one for both without guessing at a hierarchy.
        sign = -1.0 if (ax.y > 0.0 and CHAIN_POINTS_DOWN) else 1.0

        # Length: nearest bone sitting on that ray, inside a tight cone.
        length = None
        for j in range(count):
            if i == j:
                continue
            delta = origins[j] - origins[i]
            along = delta.dot(ax) * sign
            if along <= 1e-4:
                continue
            perp = (delta - ax * (along * sign)).length
            if perp > along * BONE_AXIS_CONE or perp > perp_budget:
                continue
            if length is None or along < length:
                length = along

        result.append((length if length else DEFAULT_BONE_LENGTH, sign))

    return result


def build_armature(model, collection):
    world_mats = _bone_world_matrices(model.bone_matrices)
    orientation = _infer_bone_orientation(world_mats)

    arm_data = bpy.data.armatures.new(model.name + "_Armature")
    arm_obj = bpy.data.objects.new(model.name + "_Armature", arm_data)
    collection.objects.link(arm_obj)

    prev_active = bpy.context.view_layer.objects.active
    if prev_active is not None and prev_active.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')

    bpy.context.view_layer.objects.active = arm_obj
    bpy.ops.object.mode_set(mode='EDIT')
    try:
        for b, (wm, (length, sign)) in enumerate(zip(world_mats, orientation)):
            fix = _BONE_AXIS_FIX_POS if sign > 0.0 else _BONE_AXIS_FIX_NEG
            eb = arm_data.edit_bones.new("bone_%02d" % b)
            eb.head = (0.0, 0.0, 0.0)
            eb.tail = (0.0, max(length, 1e-3), 0.0)   # non-zero length required before .matrix
            eb.matrix = wm @ fix
    finally:
        bpy.ops.object.mode_set(mode='OBJECT')

    return arm_obj


# --- MESH CONSTRUCTION -------------------------------------------------------------------------

def _material_for(hash_value):
    """Deterministic viewport colour so repeat imports and batch imports stay consistent."""
    mat_id = hash_value & 0xFFFF
    flags = hash_value >> 16
    name = "PD_%04X_%04X" % (mat_id, flags)

    mat = bpy.data.materials.get(name)
    if mat is not None:
        return mat

    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    # Cheap hash spread so distinct materials are visually distinguishable.
    h = (hash_value * 2654435761) & 0xFFFFFFFF
    rgb = (0.35 + ((h >> 16) & 0xFF) / 400.0,
           0.35 + ((h >> 8) & 0xFF) / 400.0,
           0.35 + (h & 0xFF) / 400.0)
    mat.diffuse_color = (rgb[0], rgb[1], rgb[2], 1.0)
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf is not None:
        bsdf.inputs["Base Color"].default_value = (rgb[0], rgb[1], rgb[2], 1.0)
    mat["pd_material_id"] = mat_id
    mat["pd_material_flags"] = flags
    return mat


def _apply_vertex_colors(mesh, model):
    if not IMPORT_VERTEX_COLORS or model.colors is None:
        return
    if not hasattr(mesh, "color_attributes"):
        return  # Blender < 3.2

    attr = mesh.color_attributes.new(name="Color", type='BYTE_COLOR', domain='CORNER')

    flat = []
    src = model.colors
    for loop in mesh.loops:
        flat.extend(src[loop.vertex_index])

    # BYTE_COLOR stores bytes but the `color` accessor round-trips through linear space.
    # `color_srgb` writes the bytes verbatim, which is what we want for baked game data.
    try:
        attr.data.foreach_set("color_srgb", flat)
    except (TypeError, AttributeError):
        attr.data.foreach_set("color", flat)
    mesh.update()


def build_mesh(model, collection):
    mesh = bpy.data.meshes.new(model.name)
    obj = bpy.data.objects.new(model.name, mesh)
    collection.objects.link(obj)

    mesh.from_pydata(model.positions, [], model.faces)
    mesh.update(calc_edges=True)

    # --- Materials. One slot per submesh, in submesh order, so face_material indexes
    # straight into the slot list. Two submeshes sharing a hash reuse the same material
    # datablock but still get their own slot, which keeps the mapping trivial.
    for sm in model.submeshes:
        obj.data.materials.append(_material_for(sm['material']))

    if len(mesh.polygons) == len(model.face_material):
        mesh.polygons.foreach_set("material_index", model.face_material)
    else:
        # Should not happen now that degenerates are pre-filtered, but never silently
        # produce a wrong material assignment.
        print("   [!] %s: Blender kept %d of %d faces - material mapping skipped"
              % (model.name, len(mesh.polygons), len(model.face_material)))

    for poly in mesh.polygons:
        poly.use_smooth = True

    # --- UVs
    uv_layer = mesh.uv_layers.new(name="UVMap")
    flat_uv = []
    src_uv = model.uvs
    for loop in mesh.loops:
        flat_uv.extend(src_uv[loop.vertex_index])
    uv_layer.data.foreach_set("uv", flat_uv)

    _apply_vertex_colors(mesh, model)

    # --- Custom split normals. Must come after geometry and UVs are settled, because
    # mesh.update()/validate() can discard them.
    mesh.normals_split_custom_set_from_vertices(model.normals)
    if hasattr(mesh, "use_auto_smooth"):
        mesh.use_auto_smooth = True   # removed in Blender 4.1+, harmless to guard

    mesh.update()
    return obj


def apply_skinning(obj, arm_obj, model):
    groups = {}
    for b in range(len(model.bone_matrices)):
        groups[b] = obj.vertex_groups.new(name="bone_%02d" % b)

    for v_idx, influences in enumerate(model.skin):
        for bone_idx, weight in influences:
            groups[bone_idx].add([v_idx], weight, 'REPLACE')

    obj.parent = arm_obj
    mod = obj.modifiers.new(type='ARMATURE', name='Armature')
    mod.object = arm_obj
    mod.use_vertex_groups = True


# --- TOP LEVEL ---------------------------------------------------------------------------------

def import_pd_model(filepath):
    try:
        with open(filepath, 'rb') as f:
            buf = f.read()
    except (IOError, OSError) as e:
        print("   [!] cannot read %s: %s" % (filepath, e))
        return False

    try:
        model = parse_pd_model(buf, os.path.basename(filepath))
    except (struct.error, ValueError, ZeroDivisionError):
        return False   # not a model segment

    if model is None:
        return False

    collection = bpy.context.collection
    obj = build_mesh(model, collection)

    arm_obj = None
    if model.is_skinned:
        arm_obj = build_armature(model, collection)
        apply_skinning(obj, arm_obj, model)

    # Object-level transform on the root only, so the bind pose on disk stays untouched.
    root = arm_obj if arm_obj is not None else obj
    xform = mathutils.Matrix.Identity(4)
    if CONVERT_Y_UP_TO_Z_UP:
        xform = _Y_UP_TO_Z_UP @ xform
    if IMPORT_SCALE != 1.0:
        xform = mathutils.Matrix.Scale(IMPORT_SCALE, 4) @ xform
    root.matrix_world = xform

    root["pd_draw_distance"] = model.draw_distance
    root["pd_submesh_groups"] = str(model.submesh_groups)

    print("   [+] %-42s %5d verts  %5d tris  %2d bones  %d submeshes in %d group(s)  cull %.0f"
          % (model.name, len(model.positions), len(model.faces),
             len(model.bone_matrices), len(model.submeshes),
             len(model.submesh_groups), model.draw_distance))
    return True


def execute_importer():
    print("[*] Perfect Dark XBLA importer v2.0 (mode: %s)" % IMPORT_MODE)

    if IMPORT_MODE == "FILE":
        if not os.path.isfile(TARGET_PATH):
            print("[!] Invalid file path: %s" % TARGET_PATH)
            return
        if import_pd_model(TARGET_PATH):
            print("[*] Imported %s" % os.path.basename(TARGET_PATH))
        else:
            print("[!] Not a recognised model: %s" % TARGET_PATH)
        return

    if IMPORT_MODE == "FOLDER":
        if not os.path.isdir(TARGET_PATH):
            print("[!] Invalid folder path: %s" % TARGET_PATH)
            return
        ok = 0
        skipped = 0
        for filename in sorted(os.listdir(TARGET_PATH)):
            filepath = os.path.join(TARGET_PATH, filename)
            if not os.path.isfile(filepath):
                continue
            try:
                if import_pd_model(filepath):
                    ok += 1
                else:
                    skipped += 1
            except Exception as e:
                print("   [!] Error importing %s: %s" % (filename, e))
        print("[*] Batch complete. %d models imported, %d segments skipped." % (ok, skipped))
        return

    print("[!] IMPORT_MODE must be 'FILE' or 'FOLDER'")


execute_importer()

# ---------------------------------------------------------------------------------------------------
