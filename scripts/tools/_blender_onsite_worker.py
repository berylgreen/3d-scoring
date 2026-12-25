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


def _import_fbx(filepath: str):
    """优先使用 Blender 5.x 原生 C++ ufbx 导入器（修复 3ds Max Group+Mirror 负缩放错位 Bug），旧版自动回退"""
    if hasattr(bpy.ops.wm, "fbx_import"):
        try:
            bpy.ops.wm.fbx_import(filepath=filepath)
            return
        except Exception:
            pass
    bpy.ops.import_scene.fbx(filepath=filepath)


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


def _remove_imported_lights_and_cameras():
    """清理 FBX 导入自带的灯光、相机对象以及灯光代理网格，避免干扰白模渲染与包围盒"""
    removed = []
    light_proxy_kw = ("vraylight", "arnoldlight", "photometric", "skylight", "targetdirect", "targetspot", "freedirect", "freespot", "omnilight", "灯光")
    for obj in list(bpy.context.scene.objects):
        if obj.type in ("LIGHT", "CAMERA"):
            removed.append(f"{obj.type}:{obj.name}")
            bpy.data.objects.remove(obj, do_unlink=True)
        elif obj.type == "MESH":
            nl = obj.name.lower()
            if any(k in nl for k in light_proxy_kw):
                removed.append(f"LIGHT_MESH:{obj.name}")
                bpy.data.objects.remove(obj, do_unlink=True)
    return removed


def _is_finite_vec(v: Vector, limit: float = 1e6) -> bool:
    return (
        math.isfinite(v.x) and math.isfinite(v.y) and math.isfinite(v.z)
        and abs(v.x) < limit and abs(v.y) < limit and abs(v.z) < limit
    )


def _detect_and_hide_outliers(mesh_objs):
    """
    检测并隐藏（最多迭代 2 轮，消除多层远距离杂物对中位数的阶梯污染）：
    1. 坐标爆炸/NaN/Inf 的损坏网格（防止把相机拉到无穷远导致白屏/灰屏）
    2. 远离主体建筑群的孤立杂物（按 P50/P80 距离断层判定；对物理尺寸远小于主体的迷你件不因高分段面数而放过）
    """
    hidden = []
    valid_records = []

    for obj in mesh_objs:
        wpts = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
        if not wpts or not all(_is_finite_vec(p) for p in wpts):
            obj.hide_render = True
            obj.hide_viewport = True
            hidden.append(obj.name)
            continue
        omin = Vector((min(p.x for p in wpts), min(p.y for p in wpts), min(p.z for p in wpts)))
        omax = Vector((max(p.x for p in wpts), max(p.y for p in wpts), max(p.z for p in wpts)))
        wsize = omax - omin
        if not _is_finite_vec(wsize):
            obj.hide_render = True
            obj.hide_viewport = True
            hidden.append(obj.name)
            continue
        npoly = len(obj.data.polygons)
        max_dim = max(wsize.x, wsize.y, wsize.z)
        valid_records.append((obj, (omin + omax) * 0.5, npoly, max_dim))

    # 最多 2 轮迭代清理（应对 4800m + 250m 多层离群杂物）
    for _ in range(2):
        active = [r for r in valid_records if not r[0].hide_render]
        if len(active) < 5:
            break

        xs = sorted(r[1].x for r in active)
        ys = sorted(r[1].y for r in active)
        zs = sorted(r[1].z for r in active)
        mid = len(active) // 2
        med = Vector((xs[mid], ys[mid], zs[mid]))

        total_polys = sum(r[2] for r in active)
        dists = [(r[0], (r[1] - med).length, r[2], r[3]) for r in active]
        sorted_d = sorted(x[1] for x in dists)
        p50 = max(sorted_d[len(sorted_d) // 2], 1e-4)
        p80 = sorted_d[min(len(sorted_d) - 1, int(len(sorted_d) * 0.80))]
        p95 = sorted_d[min(len(sorted_d) - 1, int(len(sorted_d) * 0.95))]
        core_radius = max(p80, 1e-4)

        # 主体核心区内最大对象尺寸（用于区分远方迷你高面小件 vs 真正大建筑，并保护地台/建筑本体范围内的正常构件）
        core_objs = [x for x in dists if x[1] <= max(p50 * 2.5, core_radius * 1.1)]
        body_max_dim = max((x[3] for x in core_objs), default=1.0)

        # 物理距离护栏：距主体中心未超过主体最大建筑/地台尺寸 1.5 倍的构件，绝不视为远方孤立杂物（防止误杀地台边缘栅栏/门窗）
        min_outlier_dist = body_max_dim * 1.5
        gap_threshold = max(core_radius * 2.0, p95 * 1.5)
        candidates = []
        for obj, d, npoly, max_dim in dists:
            if d <= min_outlier_dist:
                continue
            is_far = (d > p50 * 5.0) or (d > core_radius * 2.8) or (d > gap_threshold)
            if not is_far:
                continue
            is_tiny_prop = max_dim < body_max_dim * 0.35
            is_low_poly = (total_polys == 0) or (npoly < total_polys * 0.20)
            if is_tiny_prop or is_low_poly:
                candidates.append((obj, npoly, is_tiny_prop))

        if not candidates or len(candidates) > max(2, int(len(active) * 0.45)):
            break

        # 安全阀：非迷你件的离群总面数不能超过 25%（迷你小件无论面数多少均可安全隐藏）
        non_tiny_polys = sum(p for _, p, tiny in candidates if not tiny)
        if total_polys > 0 and non_tiny_polys >= total_polys * 0.25:
            break

        for obj, _, _ in candidates:
            obj.hide_render = True
            obj.hide_viewport = True
            hidden.append(obj.name)

    return hidden


def _is_open_sheet(mesh) -> bool:
    """检查网格是否为开放单面片（存在边界边），用于排除封闭 Box 墙板/木条"""
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        return any(len(e.link_faces) == 1 for e in bm.edges)
    finally:
        bm.free()


def _detect_and_hide_ref_planes(mesh_objs, scene_radius: float = 1.0):
    """
    精准检测并隐藏建模残留的垂直参考图底板，同时避免误伤薄 Box 墙板或细长木条：
    - 零厚度开放宽幅竖直单面片（兼容任意缩放单位，含 0.5m 迷你场景）
    - 显式命名为 plane/平面/参考/背景/ref 的极薄宽幅竖直片
    - 极扁巨幅封闭 Box 背景板（<=12 面、厚宽比 <2%、尺寸占场景跨度 >55%×40%）
    """
    scene_scale = max(scene_radius * 2.0, 1e-4)
    ref_keywords = ("plane", "平面", "参考", "背景", "底图", "原图", "ref", "image", "img")
    hidden = []

    # 计算主体稳健核心跨度，避免巨幅远距离底板自身拉大 scene_scale 导致相对占比被稀释
    centers = []
    for obj in mesh_objs:
        if obj.hide_render:
            continue
        wpts = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
        if wpts and all(_is_finite_vec(p) for p in wpts):
            omin = Vector((min(p.x for p in wpts), min(p.y for p in wpts), min(p.z for p in wpts)))
            omax = Vector((max(p.x for p in wpts), max(p.y for p in wpts), max(p.z for p in wpts)))
            centers.append((omin + omax) * 0.5)
    core_scale = scene_scale
    if len(centers) >= 5:
        med = Vector((
            sorted(c.x for c in centers)[len(centers) // 2],
            sorted(c.y for c in centers)[len(centers) // 2],
            sorted(c.z for c in centers)[len(centers) // 2],
        ))
        sd = sorted((c - med).length for c in centers)
        p80 = sd[min(len(sd) - 1, int(len(sd) * 0.80))]
        if p80 > 1e-4:
            core_scale = min(scene_scale, p80 * 2.5)

    for obj in mesh_objs:
        if obj.hide_render:
            continue
        mesh = obj.data
        npoly = len(mesh.polygons)
        if npoly == 0 or npoly > 64:
            continue

        local_dims = sorted([obj.dimensions.x, obj.dimensions.y, obj.dimensions.z])
        if local_dims[2] <= 1e-6 or local_dims[1] <= 1e-6:
            continue
        world_zs = [(obj.matrix_world @ Vector(c)).z for c in obj.bound_box]
        world_height = max(world_zs) - min(world_zs) if world_zs else 0.0

        # 必须是宽幅竖直矩形大片（排除细长木条、小零件及水平地面）
        if local_dims[2] <= scene_scale * 0.22:
            continue
        if local_dims[1] <= scene_scale * 0.15:
            continue
        if world_height <= scene_scale * 0.15:
            continue
        if (local_dims[2] / local_dims[1]) > 4.0:
            continue

        name_lower = obj.name.lower().strip()
        is_named_ref = (name_lower == "图") or any(k in name_lower for k in ref_keywords)
        thick_ratio = local_dims[0] / local_dims[2]

        # A. 真正零厚度大片（涵盖开放单面 Plane 以及 3ds Max 中 Height=0 的压扁 Box 参考板）
        is_zero_thick_sheet = (thick_ratio < 0.001) or (thick_ratio < 0.002 and _is_open_sheet(mesh))
        # B. 显式命名参考底板
        is_named_thin_ref = is_named_ref and thick_ratio < 0.05
        # C. 极扁巨幅封闭 Box 背景板（用主体核心跨度 core_scale 衡量，免疫自举拉偏）
        is_giant_flat_box = (
            npoly <= 12
            and thick_ratio < 0.02
            and local_dims[2] > core_scale * 0.45
            and local_dims[1] > core_scale * 0.35
        )

        if is_zero_thick_sheet or is_named_thin_ref or is_giant_flat_box:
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
    boundary_edges = 0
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
                lf = len(edge.link_faces)
                if lf == 1:
                    # 开放单面/未封口切面的普通边界边，不计入非流形拓扑错误
                    boundary_edges += 1
                elif not edge.is_manifold:
                    # 仅 3+ 面共边、孤立线边或法线矛盾等真正非流形边计入错误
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
        "boundary_edges": boundary_edges,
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
    wire_mat.diffuse_color = (0.02, 0.03, 0.05, 1.0)
    wire_mat.roughness = 1.0

    for obj in mesh_objs:
        obj.data.materials.clear()
        obj.data.materials.append(clay_mat)
        obj.data.materials.append(wire_mat)
        for poly in obj.data.polygons:
            poly.material_index = 0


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
    enable_clean = (args[3].strip().lower() not in ("0", "false", "no", "off")) if len(args) > 3 else True
    metrics_only = (args[4].strip().lower() in ("1", "true", "yes", "on")) if len(args) > 4 else False

    if renders_dir:
        os.makedirs(renders_dir, exist_ok=True)
    result = {"status": "error", "renders": {}}

    try:
        # 1. 处理终稿 FBX
        if not final_fbx or not os.path.exists(final_fbx):
            print(MARKER + json.dumps({"status": "missing", "poly_count": 0, "error": "未找到终稿 .fbx 文件"}, ensure_ascii=False))
            return

        _clear_scene()
        _setup_workbench_render(res=1024)
        _import_fbx(final_fbx)
        removed_lights = _remove_imported_lights_and_cameras()

        mesh_objs = [o for o in bpy.context.scene.objects if o.type == "MESH"]
        if not mesh_objs:
            print(MARKER + json.dumps({"status": "empty", "poly_count": 0, "error": "终稿 FBX 中无 Mesh 对象"}, ensure_ascii=False))
            return

        final_metrics, center, radius = _collect_mesh_metrics(mesh_objs)
        raw_mesh_count = final_metrics["mesh_count"]
        raw_poly_count = final_metrics["poly_count"]
        hidden_outliers = []
        hidden_ref_planes = []
        visible_meshes = mesh_objs
        if enable_clean:
            # 1) 先过滤坐标爆炸与孤立远距离物体，重新计算有效包围盒与指标
            hidden_outliers = _detect_and_hide_outliers(mesh_objs)
            visible_meshes = [o for o in mesh_objs if not o.hide_render]
            if hidden_outliers and visible_meshes:
                final_metrics, center, radius = _collect_mesh_metrics(visible_meshes)
            # 2) 再基于干净包围盒尺度检测并隐藏垂直参考图底板，同步刷新几何指标，确保与渲染画面一致
            hidden_ref_planes = _detect_and_hide_ref_planes(visible_meshes or mesh_objs, scene_radius=radius)
            visible_meshes = [o for o in mesh_objs if not o.hide_render]
            if hidden_ref_planes and visible_meshes:
                final_metrics, center, radius = _collect_mesh_metrics(visible_meshes)
        final_metrics["raw_mesh_count"] = raw_mesh_count
        final_metrics["raw_poly_count"] = raw_poly_count
        final_metrics["cleanup_enabled"] = enable_clean
        final_metrics["hidden_outliers"] = hidden_outliers
        final_metrics["hidden_ref_planes"] = hidden_ref_planes
        if removed_lights:
            final_metrics["removed_lights"] = removed_lights
        final_metrics["fbx_file"] = os.path.basename(final_fbx)
        final_metrics["fbx_size_mb"] = round(os.path.getsize(final_fbx) / (1024 * 1024), 2)

        if metrics_only:
            result.update(final_metrics)
            result["status"] = "ok"
            print(MARKER + json.dumps(result, ensure_ascii=False))
            return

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

        # 渲染对角双视角线框叠加拼图（-45° 与 135°，完整覆盖四个立面与顶面，消除单视角盲区）
        # 注意：3ds Max 导出的 FBX 常带 0.0254/0.01 世界缩放，必须按各物体世界缩放反算局部线宽
        world_wire_thickness = max(1e-4, radius * 0.0042)
        for obj in (visible_meshes or mesh_objs):
            sx, sy, sz = (abs(s) for s in obj.matrix_world.to_scale())
            avg_scale = max((sx + sy + sz) / 3.0, 1e-5)
            mod = obj.modifiers.new(name="OnsiteWireframe", type="WIREFRAME")
            mod.thickness = world_wire_thickness / avg_scale
            mod.use_replace = False
            mod.use_even_offset = False
            mod.use_relative_offset = False
            mod.offset = 0.8
            mod.material_offset = 1
        wire_out = os.path.join(renders_dir, "4_终稿主视角线框.png")
        wire_a = os.path.join(renders_dir, "_tmp_wire_a.png")
        wire_b = os.path.join(renders_dir, "_tmp_wire_b.png")
        _aim_camera(cam, center, radius, -45.0, 30.0)
        _render_to(wire_a)
        _aim_camera(cam, center, radius, 135.0, 30.0)
        _render_to(wire_b)

        try:
            import numpy as np
            img_a = bpy.data.images.load(wire_a, check_existing=False)
            img_b = bpy.data.images.load(wire_b, check_existing=False)
            w_a, h_a = img_a.size[0], img_a.size[1]
            w_b, h_b = img_b.size[0], img_b.size[1]
            if w_a > 0 and h_a > 0 and (w_a, h_a) == (w_b, h_b):
                buf_a = np.empty(w_a * h_a * 4, dtype=np.float32)
                buf_b = np.empty(w_b * h_b * 4, dtype=np.float32)
                img_a.pixels.foreach_get(buf_a)
                img_b.pixels.foreach_get(buf_b)
                arr_a = buf_a.reshape((h_a, w_a, 4))
                arr_b = buf_b.reshape((h_b, w_b, 4))
                div_w = 4
                divider = np.full((h_a, div_w, 4), (0.18, 0.18, 0.18, 1.0), dtype=np.float32)
                merged = np.concatenate([arr_a, divider, arr_b], axis=1)
                out_w = w_a + div_w + w_b
                comp = bpy.data.images.new("OnsiteWireComposite", width=out_w, height=h_a, alpha=False)
                comp.pixels.foreach_set(merged.ravel())
                comp.filepath_raw = wire_out
                comp.file_format = "PNG"
                comp.save()
                bpy.data.images.remove(comp)
            else:
                os.replace(wire_a, wire_out)
            bpy.data.images.remove(img_a)
            bpy.data.images.remove(img_b)
        except Exception:
            if os.path.exists(wire_a):
                os.replace(wire_a, wire_out)
        finally:
            for tmp_p in (wire_a, wire_b):
                if os.path.exists(tmp_p):
                    try:
                        os.remove(tmp_p)
                    except OSError:
                        pass
        result["renders"]["4_终稿主视角线框.png"] = wire_out

        # 2. 若有初稿 FBX，渲染初稿对比图并计算演进指标
        if draft_fbx and os.path.exists(draft_fbx):
            try:
                _clear_scene()
                _setup_workbench_render(res=768)
                _import_fbx(draft_fbx)
                _remove_imported_lights_and_cameras()
                d_meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
                if d_meshes:
                    draft_metrics, d_center, d_radius = _collect_mesh_metrics(d_meshes)
                    d_visible = d_meshes
                    if enable_clean:
                        d_outliers = _detect_and_hide_outliers(d_meshes)
                        d_visible = [o for o in d_meshes if not o.hide_render]
                        if d_outliers and d_visible:
                            _, d_center, d_radius = _collect_mesh_metrics(d_visible)
                        d_hidden = _detect_and_hide_ref_planes(d_visible or d_meshes, scene_radius=d_radius)
                        d_visible = [o for o in d_meshes if not o.hide_render]
                        if d_hidden and d_visible:
                            _, d_center, d_radius = _collect_mesh_metrics(d_visible)
                    _assign_clay_materials(d_visible or d_meshes)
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
