# -*- coding: utf-8 -*-
"""
Blender Headless Worker 脚本（由 inspect_fbx.py 通过 blender --background --python 调用）
提取 .fbx 的客观几何指标：面数、四边面/三角面/N-gon 比例、非流形边、UV 通道、材质数与包围盒尺度。
"""

import json
import sys

import bpy
import bmesh
from mathutils import Vector


MARKER = "__FBX_METRICS_JSON__:"


def main():
    argv = sys.argv
    if "--" not in argv:
        print(MARKER + json.dumps({"status": "error", "error": "missing fbx_path argument"}, ensure_ascii=False))
        return

    fbx_path = argv[argv.index("--") + 1]

    try:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.import_scene.fbx(filepath=fbx_path)

        mesh_objs = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
        if not mesh_objs:
            print(MARKER + json.dumps({
                "status": "empty",
                "mesh_count": 0,
                "poly_count": 0,
                "error": "FBX 中未检测到任何 Mesh 对象"
            }, ensure_ascii=False))
            return

        total_verts = 0
        total_polys = 0
        quad_count = 0
        tri_count = 0
        ngon_count = 0
        non_manifold_edges = 0
        loose_verts = 0
        uv_missing_meshes = 0
        materials = set()

        min_v = Vector((float("inf"), float("inf"), float("inf")))
        max_v = Vector((float("-inf"), float("-inf"), float("-inf")))

        for obj in mesh_objs:
            mesh = obj.data
            if not mesh.uv_layers or len(mesh.uv_layers) == 0:
                uv_missing_meshes += 1

            for mat in mesh.materials:
                if mat is not None:
                    materials.add(mat.name)

            # 世界空间包围盒
            for corner in obj.bound_box:
                wc = obj.matrix_world @ Vector(corner)
                min_v.x = min(min_v.x, wc.x)
                min_v.y = min(min_v.y, wc.y)
                min_v.z = min(min_v.z, wc.z)
                max_v.x = max(max_v.x, wc.x)
                max_v.y = max(max_v.y, wc.y)
                max_v.z = max(max_v.z, wc.z)

            bm = bmesh.new()
            try:
                bm.from_mesh(mesh)
                total_verts += len(bm.verts)
                total_polys += len(bm.faces)

                for face in bm.faces:
                    vlen = len(face.verts)
                    if vlen == 4:
                        quad_count += 1
                    elif vlen == 3:
                        tri_count += 1
                    elif vlen > 4:
                        ngon_count += 1

                for edge in bm.edges:
                    if not edge.is_manifold:
                        non_manifold_edges += 1

                for vert in bm.verts:
                    if len(vert.link_edges) == 0:
                        loose_verts += 1
            finally:
                bm.free()

        dims = [
            round(max(0.0, max_v.x - min_v.x), 3),
            round(max(0.0, max_v.y - min_v.y), 3),
            round(max(0.0, max_v.z - min_v.z), 3),
        ] if min_v.x != float("inf") else [0.0, 0.0, 0.0]

        denom = total_polys if total_polys > 0 else 1
        metrics = {
            "status": "ok",
            "mesh_count": len(mesh_objs),
            "vertex_count": total_verts,
            "poly_count": total_polys,
            "quad_count": quad_count,
            "tri_count": tri_count,
            "ngon_count": ngon_count,
            "quad_ratio": round(quad_count / denom * 100, 1),
            "tri_ratio": round(tri_count / denom * 100, 1),
            "ngon_ratio": round(ngon_count / denom * 100, 1),
            "non_manifold_edges": non_manifold_edges,
            "loose_verts": loose_verts,
            "has_uv": uv_missing_meshes == 0,
            "uv_missing_meshes": uv_missing_meshes,
            "material_count": len(materials),
            "dimensions_m": dims,
        }
        print(MARKER + json.dumps(metrics, ensure_ascii=False))
    except Exception as e:
        print(MARKER + json.dumps({"status": "error", "error": str(e)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
