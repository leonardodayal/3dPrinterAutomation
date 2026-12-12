"""Runs INSIDE Blender (its own Python, no printloop imports):

    blender -b --factory-startup --python-exit-code 1 --python blender_harness.py -- model.py out.stl params.json

1. runs Claude's model script (model.py) in an empty scene (`bpy`, `bmesh`, `math`, `Vector`, `Matrix` are given);
2. makes the result printable: every visible mesh/curve/metaball/text object is converted to a mesh with its
   modifiers applied and joined into one object, voxel-remeshed into a single watertight solid, uniformly scaled
   to fit params["size_mm"] (0 = no limit on that axis), cut flat at the bottom (params["base_cut_mm"]),
   then centred on x/y and set on z=0;
3. exports out.stl (1 Blender unit = 1 mm) and writes out.json: {bbox_mm, triangles, non_manifold_edges}.
Errors in model.py exit with code 1 and the traceback on stderr (fed back to Claude).
"""
import json
import math
import sys
import traceback

import bmesh
import bpy
from mathutils import Matrix, Vector


def clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


PARTS = []  # name, type, size and position of each object before merging (fed to the review as analysis)


def to_single_mesh():
    deps = bpy.context.evaluated_depsgraph_get()
    kept = []
    for ob in list(bpy.context.scene.objects):
        if ob.type not in {"MESH", "CURVE", "SURFACE", "META", "FONT"} or ob.hide_get() or ob.hide_render:
            continue
        me = bpy.data.meshes.new_from_object(ob.evaluated_get(deps), depsgraph=deps)
        if len(me.polygons) == 0:
            continue
        me.transform(ob.matrix_world)
        kept.append(me)
        vs = [v.co for v in me.vertices]
        lo = [min(v[i] for v in vs) for i in range(3)]
        hi = [max(v[i] for v in vs) for i in range(3)]
        PARTS.append({"name": ob.name, "type": ob.type, "faces": len(me.polygons),
                      "size": [round(hi[i] - lo[i], 1) for i in range(3)],
                      "center": [round((hi[i] + lo[i]) / 2, 1) for i in range(3)]})
    if not kept:
        raise RuntimeError("The script created no visible mesh geometry")
    bm = bmesh.new()
    for me in kept:
        bm.from_mesh(me)
    out = bpy.data.meshes.new("model")
    bm.to_mesh(out)
    bm.free()
    for ob in list(bpy.context.scene.objects):
        bpy.data.objects.remove(ob, do_unlink=True)
    obj = bpy.data.objects.new("model", out)
    bpy.context.scene.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    return obj


def bounds(obj):
    vs = [v.co for v in obj.data.vertices]
    lo = Vector((min(v.x for v in vs), min(v.y for v in vs), min(v.z for v in vs)))
    hi = Vector((max(v.x for v in vs), max(v.y for v in vs), max(v.z for v in vs)))
    return lo, hi


def apply_modifier(obj, mod):
    with bpy.context.temp_override(object=obj, active_object=obj):
        bpy.ops.object.modifier_apply(modifier=mod.name)


def bottom_cut_height(obj, zlo, zhi):
    """Height above the lowest point to cut at: where 90 % of the downward-facing area near the bottom is."""
    window = min(3.0, 0.08 * (zhi - zlo))
    faces = []
    for f in obj.data.polygons:
        z = f.center.z - zlo
        if f.normal.z < -0.9 and z <= window:
            faces.append((z, f.area))
    if not faces:
        return 0.0
    faces.sort()
    total, acc = sum(a for _, a in faces), 0.0
    for z, a in faces:
        acc += a
        if acc >= 0.9 * total:
            return min(window, z + 0.05)
    return 0.0


def make_printable(obj, size_mm, base_cut_mm):
    lo, hi = bounds(obj)
    dims = hi - lo
    # Uniform scale so the model fits the requested box (the tightest limit decides).
    limits = [size_mm[i] / dims[i] for i in range(3) if size_mm[i] > 0 and dims[i] > 1e-6]
    if limits:
        obj.data.transform(Matrix.Scale(min(limits), 4))
    lo, hi = bounds(obj)
    biggest = max(hi - lo)
    # One watertight solid: voxel remesh merges overlapping parts and closes holes.
    mod = obj.modifiers.new("remesh", "REMESH")
    mod.mode, mod.voxel_size, mod.use_smooth_shade = "VOXEL", max(0.12, biggest / 350), True
    mod.adaptivity = 0.0
    apply_modifier(obj, mod)
    # Flat base: cut a thin slice off the bottom and close the cut. Cut where most of the downward-facing
    # bottom surface is (within the lowest 3 mm / 8 %), so a base disc that a toe pokes below still lands flat.
    lo, hi = bounds(obj)
    base_cut_mm = max(base_cut_mm, bottom_cut_height(obj, lo.z, hi.z))
    if base_cut_mm > 0:
        bm = bmesh.new()
        bm.from_mesh(obj.data)
        geom = bm.verts[:] + bm.edges[:] + bm.faces[:]
        res = bmesh.ops.bisect_plane(bm, geom=geom, plane_co=(0, 0, lo.z + base_cut_mm), plane_no=(0, 0, 1),
                                     clear_inner=True)
        cut_edges = [e for e in res["geom_cut"] if isinstance(e, bmesh.types.BMEdge)]
        if cut_edges:
            bmesh.ops.holes_fill(bm, edges=cut_edges, sides=0)
        bmesh.ops.triangulate(bm, faces=bm.faces[:])
        bm.to_mesh(obj.data)
        bm.free()
    lo, hi = bounds(obj)
    obj.data.transform(Matrix.Translation((-(lo.x + hi.x) / 2, -(lo.y + hi.y) / 2, -lo.z)))
    obj.data.update()


def report(obj):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    non_manifold = sum(1 for e in bm.edges if not e.is_manifold)
    bmesh.ops.triangulate(bm, faces=bm.faces[:])
    tris = len(bm.faces)
    bm.free()
    lo, hi = bounds(obj)
    return {"bbox_mm": [round(hi[i] - lo[i], 2) for i in range(3)], "triangles": tris,
            "non_manifold_edges": non_manifold}


def main():
    argv = sys.argv[sys.argv.index("--") + 1:]
    script, out_stl, params_path = argv[0], argv[1], argv[2]
    params = json.load(open(params_path))
    clear_scene()
    code = open(script).read()
    try:
        exec(compile(code, script, "exec"), {"bpy": bpy, "bmesh": bmesh, "math": math, "Vector": Vector,
                                             "Matrix": Matrix, "__name__": "__main__"})
    except Exception:
        traceback.print_exc()
        sys.exit(1)
    obj = to_single_mesh()
    make_printable(obj, params.get("size_mm") or [0, 0, 0], float(params.get("base_cut_mm", 0.4)))
    for o in bpy.context.scene.objects:
        o.select_set(o == obj)
    bpy.ops.wm.stl_export(filepath=out_stl, export_selected_objects=True, apply_modifiers=True)
    info = report(obj)
    info["parts_before_scaling"] = PARTS
    json.dump(info, open(out_stl[:-4] + ".json", "w"))
    print("PRINTLOOP_RESULT " + json.dumps(info))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        sys.exit(1)
