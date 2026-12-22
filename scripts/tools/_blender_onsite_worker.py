# -*- coding: utf-8 -*-
"""
Blender 5.3 Headless 现场考察自动出图 + 初终稿拓扑演进体检 Worker
功能：
1. 导入终稿 .fbx -> 提取完整 bmesh 几何指标 -> 自动对焦渲染 3 视角白模 + 1 视角线框叠加图
2. 若提供初稿 .fbx -> 提取初稿几何指标 -> 渲染 1 张初稿对比白模 -> 计算初终稿演进增量
"""

import json
import math
import os
import sys

import bpy
import bmesh
from mathutils import Vector

MARKER = "__ONSITE_RENDER_JSON__:"


def _clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def _setup_workbench_render(res: int = 1024):
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_WORKBENCH"
    scene.render.resolution_x = res
    scene.render.resolution_y = res
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.film_transparent = False

    # 柔和亮灰背景，白模对比清晰
    if scene.world is None:
        scene.world = bpy.data.worlds.new("OnsiteWorld")
    scene.world.color = (0.14, 0.16, 0.19)

    shading = scene.display.shading
    shading.light = "STUDIO"
    shading.color_type = "MATERIAL"
    shading.show_shadows = True
    shading.shadow_intensity = 0.45
    shading.show_cavity = True
    shading.cavity_type = "BOTH"
    shading.cavity_ridge_factor = 0.8
    shading.cavity_valley_factor = 0.8


def _detect_and_hide_ref_planes(mesh_objs):
    """检测并隐藏建模残留的垂直参考图底板（兼容旋转后的世界空间包围盒），避免遮挡主体模型"""
    hidden = []
    for obj in mesh_objs:
        if len(obj.data.polygons) > 64:
            continue
        local_dims = sorted([obj.dimensions.x, obj.dimensions.y, obj.dimensions.z])
        world_zs = [(obj.matrix_world @ Vector(c)).z for c in obj.bound_box]
        world_height = max(world_zs) - min(world_zs) if world_zs else 0.0
        # 极薄（局部最小边 < 2cm）、尺寸较大（局部最大边 > 0.5m）且世界空间竖直高度 > 0.4m（排除水平地台）
        if local_dims[0] < 0.02 and local_dims[2] > 0.5 and world_height > 0.4:
            obj.hide_render = True
            obj.hide_viewport = True
            hidden.append(obj.name)
    return hidden


def _collect_mesh_metrics(mesh_objs):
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
                vl = len(face.verts)
                if vl == 4:
                    quad_count += 1
                elif vl == 3:
                    tri_count += 1
                elif vl > 4:
                    ngon_count += 1
            for edge in bm.edges:
                if not edge.is_manifold:
                    non_manifold_edges += 1
            for vert in bm.verts:
                if len(vert.link_edges) == 0:
                    loose_verts += 1
        finally:
            bm.free()

    if min_v.x == float("inf"):
        min_v = Vector((0, 0, 0))
        max_v = Vector((1, 1, 1))

    center = (min_v + max_v) * 0.5
    size = max_v - min_v
    radius = max(size.length * 0.5, 0.1)
    denom = total_polys if total_polys > 0 else 1

    return {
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
        "dimensions_m": [round(size.x, 3), round(size.y, 3), round(size.z, 3)],
    }, center, radius


def _assign_clay_materials(mesh_objs):
    """统一替换为白模灰材质 + 深色线框备用材质，消除导入材质缺失导致的紫红色"""
    clay_mat = bpy.data.materials.new("OnsiteClayMat")
    clay_mat.diffuse_color = (0.78, 0.80, 0.83, 1.0)
    clay_mat.roughness = 0.65

    wire_mat = bpy.data.materials.new("OnsiteWireMat")
    wire_mat.diffuse_color = (0.05, 0.07, 0.10, 1.0)
    wire_mat.roughness = 0.9

    for obj in mesh_objs:
        obj.data.materials.clear()
        obj.data.materials.append(clay_mat)
        obj.data.materials.append(wire_mat)


def _create_camera(center: Vector, radius: float):
    cam_data = bpy.data.cameras.new("OnsiteCam")
    cam_data.lens = 50.0
    cam_data.clip_start = max(0.001, radius * 0.005)
    cam_data.clip_end = max(1000.0, radius * 50.0)
    cam_obj = bpy.data.objects.new("OnsiteCam", cam_data)
    bpy.context.scene.collection.objects.link(cam_obj)
    bpy.context.scene.camera = cam_obj
    return cam_obj


def _aim_camera(cam_obj, center: Vector, radius: float, azim_deg: float, elev_deg: float = 30.0, dist_factor: float = 2.7):
    az = math.radians(azim_deg)
    el = math.radians(elev_deg)
    dist = radius * dist_factor
    offset = Vector((
        dist * math.cos(el) * math.cos(az),
        dist * math.cos(el) * math.sin(az),
        dist * math.sin(el),
    ))
    cam_obj.location = center + offset
    direction = center - cam_obj.location
    cam_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def _render_to(filepath: str):
    bpy.context.scene.render.filepath = filepath
    bpy.ops.render.render(write_still=True)


def main():
    argv = sys.argv
    if "--" not in argv:
        print(MARKER + json.dumps({"status": "error", "error": "missing arguments"}))
        return

    args = argv[argv.index("--") + 1:]
    final_fbx = args[0] if len(args) > 0 else ""
    draft_fbx = args[1] if len(args) > 1 else ""
    renders_dir = args[2] if len(args) > 2 else ""

    os.makedirs(renders_dir, exist_ok=True)
    result = {"status": "error", "renders": {}}

    try:
        # 1. 处理终稿 FBX
        if not final_fbx or not os.path.exists(final_fbx):
            print(MARKER + json.dumps({"status": "missing", "poly_count": 0, "error": "未找到终稿 .fbx 文件"}, ensure_ascii=False))
            return

        _clear_scene()
        _setup_workbench_render(res=1024)
        bpy.ops.import_scene.fbx(filepath=final_fbx)

        mesh_objs = [o for o in bpy.context.scene.objects if o.type == "MESH"]
        if not mesh_objs:
            print(MARKER + json.dumps({"status": "empty", "poly_count": 0, "error": "终稿 FBX 中无 Mesh 对象"}, ensure_ascii=False))
            return

        final_metrics, center, radius = _collect_mesh_metrics(mesh_objs)
        hidden_ref_planes = _detect_and_hide_ref_planes(mesh_objs)
        visible_meshes = [o for o in mesh_objs if not o.hide_render]
        if hidden_ref_planes and visible_meshes:
            # 隐藏参考图底板后重新计算居中包围盒，防止相机因超大底板被拉远
            _, center, radius = _collect_mesh_metrics(visible_meshes)
        final_metrics["hidden_ref_planes"] = hidden_ref_planes
        final_metrics["fbx_file"] = os.path.basename(final_fbx)
        final_metrics["fbx_size_mb"] = round(os.path.getsize(final_fbx) / (1024 * 1024), 2)
        _assign_clay_materials(visible_meshes or mesh_objs)
        cam = _create_camera(center, radius)

        # 渲染 4 个等距白模视角（覆盖 360° 四个象限，避免模型朝向不同导致漏拍）
        views = [
            ("1_终稿主视角白模.png", -45.0, 30.0),
            ("2_终稿背面视角白模.png", 135.0, 30.0),
            ("3_终稿侧视角白模.png", 45.0, 28.0),
            ("6_终稿另一侧视角白模.png", -135.0, 28.0),
        ]
        for fname, az, el in views:
            out_path = os.path.join(renders_dir, fname)
            _aim_camera(cam, center, radius, az, el)
            _render_to(out_path)
            result["renders"][fname] = out_path

        # 渲染第 4 张：主视角白模 + 线框叠加（Wireframe Modifier）
        wire_thickness = max(0.001, radius * 0.0032)
        for obj in (visible_meshes or mesh_objs):
            mod = obj.modifiers.new(name="OnsiteWireframe", type="WIREFRAME")
            mod.thickness = wire_thickness
            mod.use_replace = False
            mod.use_even_offset = False
            mod.material_offset = 1
        wire_out = os.path.join(renders_dir, "4_终稿主视角线框.png")
        _aim_camera(cam, center, radius, -45.0, 30.0)
        _render_to(wire_out)
        result["renders"]["4_终稿主视角线框.png"] = wire_out

        # 2. 若有初稿 FBX，渲染初稿对比图并计算演进指标
        if draft_fbx and os.path.exists(draft_fbx):
            try:
                _clear_scene()
                _setup_workbench_render(res=768)
                bpy.ops.import_scene.fbx(filepath=draft_fbx)
                d_meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
                if d_meshes:
                    draft_metrics, d_center, d_radius = _collect_mesh_metrics(d_meshes)
                    _assign_clay_materials(d_meshes)
                    d_cam = _create_camera(d_center, d_radius)
                    draft_out = os.path.join(renders_dir, "5_初稿对比白模.png")
                    _aim_camera(d_cam, d_center, d_radius, -45.0, 30.0)
                    _render_to(draft_out)
                    result["renders"]["5_初稿对比白模.png"] = draft_out

                    final_metrics["draft_poly_count"] = draft_metrics["poly_count"]
                    final_metrics["draft_mesh_count"] = draft_metrics["mesh_count"]
                    final_metrics["poly_growth"] = final_metrics["poly_count"] - draft_metrics["poly_count"]
                    final_metrics["draft_status"] = "ok"
                else:
                    final_metrics["draft_status"] = "empty"
            except Exception as de:
                final_metrics["draft_status"] = f"error: {de}"
        else:
            final_metrics["draft_status"] = "missing"

        result.update(final_metrics)
        result["status"] = "ok"
        print(MARKER + json.dumps(result, ensure_ascii=False))
    except Exception as e:
        print(MARKER + json.dumps({"status": "error", "error": str(e)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
