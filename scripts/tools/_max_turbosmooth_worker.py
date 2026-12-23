# -*- coding: utf-8 -*-
"""
3ds Max 2022 Headless Worker (由 3dsmaxbatch.exe 调用)
功能：
1. 只读打开 .max 文件，检测场景中是否使用了 TurboSmooth 修改器
2. 若未使用 TurboSmooth 且已有学生 FBX，直接跳过不重复导出
3. 若使用了 TurboSmooth（或缺失 FBX），将所有 TurboSmooth 原地替换为 OpenSubdiv（保留细分参数），
   并以 Triangulate=False 重新导出四边面 FBX
"""

import json
import os
import shutil
import tempfile
import traceback

from pymxs import runtime as rt


def _replace_turbosmooth_with_opensubdiv():
    """遍历场景所有对象，统计并将 TurboSmooth 原地替换为 OpenSubdiv"""
    turbo_count = 0
    replaced_objects = 0

    for obj in list(rt.objects):
        try:
            mods = obj.modifiers
            mod_count = len(mods)
        except Exception:
            continue

        if mod_count == 0:
            continue

        obj_had_turbo = False
        # pymxs 修改器堆栈索引从 1 开始，自顶向下遍历
        for idx in range(1, mod_count + 1):
            try:
                m = obj.modifiers[idx - 1]
                if rt.classOf(m) == rt.TurboSmooth:
                    turbo_count += 1
                    obj_had_turbo = True
                    osd = rt.OpenSubdiv()
                    for prop in (
                        "iterations",
                        "renderIterations",
                        "useRenderIterations",
                        "isolineDisplay",
                        "enabled",
                        "enabledInViews",
                    ):
                        try:
                            if rt.isProperty(m, prop) and rt.isProperty(osd, prop):
                                setattr(osd, prop, getattr(m, prop))
                        except Exception:
                            pass
                    # 在原修改器位置上方插入 OpenSubdiv，再删除原 TurboSmooth
                    rt.addModifier(obj, osd, before=idx - 1)
                    rt.deleteModifier(obj, idx + 1)
            except Exception:
                continue

        if obj_had_turbo:
            replaced_objects += 1

    return turbo_count, replaced_objects


def _count_turbosmooth():
    """仅检测场景中 TurboSmooth 修改器数量，不做修改"""
    count = 0
    for obj in list(rt.objects):
        try:
            for m in obj.modifiers:
                if rt.classOf(m) == rt.TurboSmooth:
                    count += 1
        except Exception:
            continue
    return count


def _configure_fbx_exporter():
    """配置 FBX 导出参数：严格关闭三角化，保留四边面拓扑"""
    params = [
        ("ResetExport", None),
        ("Triangulate", False),
        ("SmoothingGroups", True),
        ("PreserveEdgeOrientation", True),
        ("SmoothMeshExport", False),
        ("Animation", False),
        ("EmbedTextures", False),
        ("Cameras", False),
        ("Lights", False),
    ]
    for name, val in params:
        try:
            if val is None:
                rt.FBXExporterSetParam(name)
            else:
                rt.FBXExporterSetParam(name, val)
        except Exception:
            pass


def _collapse_geometry_to_poly() -> int:
    """将场景几何体塌陷为 Editable_Poly，规避 ProBoolean 等复合对象导致 FBXEXP 触发 0xC0000005 崩溃"""
    collapsed = 0
    for obj in list(rt.geometry):
        try:
            rt.convertToPoly(obj)
            collapsed += 1
        except Exception:
            continue
    return collapsed


def _export_fbx_safe(out_fbx: str):
    """
    安全导出 FBX：
    1. 先导出至本地纯 ASCII 临时文件，成功后复制到目标路径（规避 SMB 写入异常与中文路径隐患）；
    2. 若首次导出触发异常（如 ProBoolean 导致 FBXEXP 内存越界 0xC0000005），
       自动将几何体塌陷为 Editable_Poly（保留四边面拓扑）后重试一次。
    返回: (exported_ok, collapsed_fallback, last_error)
    """
    out_dir = os.path.dirname(out_fbx)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="max_fbx_stage_") as stage_dir:
        stage_fbx = os.path.join(stage_dir, "export.fbx")
        last_err = ""

        # 第 1 次尝试：直接保留对象栈导出
        try:
            _configure_fbx_exporter()
            ok = rt.exportFile(stage_fbx, rt.name("noPrompt"), selectedOnly=False, using=rt.FBXEXP)
            if ok and os.path.exists(stage_fbx) and os.path.getsize(stage_fbx) > 0:
                shutil.copy2(stage_fbx, out_fbx)
                return True, False, ""
        except Exception as e:
            last_err = str(e)

        # 第 2 次尝试：塌陷几何体为 Editable_Poly 后重试（解决 ProBoolean 等复合对象崩溃）
        try:
            if os.path.exists(stage_fbx):
                os.remove(stage_fbx)
        except Exception:
            pass

        _collapse_geometry_to_poly()
        try:
            _configure_fbx_exporter()
            ok = rt.exportFile(stage_fbx, rt.name("noPrompt"), selectedOnly=False, using=rt.FBXEXP)
            if ok and os.path.exists(stage_fbx) and os.path.getsize(stage_fbx) > 0:
                shutil.copy2(stage_fbx, out_fbx)
                return True, True, ""
        except Exception as e:
            last_err = str(e)

        return False, True, last_err


def process_task(task: dict) -> dict:
    max_file = task.get("max_file", "")
    out_fbx = task.get("out_fbx", "")
    has_existing_fbx = bool(task.get("has_existing_fbx", False))
    work_id = task.get("work_id", "")

    if not max_file or not os.path.exists(max_file):
        return {"work_id": work_id, "status": "missing_max", "turbo_count": 0}

    try:
        rt.resetMaxFile(rt.name("noPrompt"))
        loaded = rt.loadMaxFile(max_file, useFileUnits=True, quiet=True)
        if not loaded:
            return {"work_id": work_id, "status": "load_failed", "turbo_count": 0}

        turbo_count = _count_turbosmooth()
        if turbo_count == 0 and has_existing_fbx:
            return {
                "work_id": work_id,
                "status": "skipped_no_turbosmooth",
                "turbo_count": 0,
                "replaced_objects": 0,
            }

        replaced_objects = 0
        if turbo_count > 0:
            turbo_count, replaced_objects = _replace_turbosmooth_with_opensubdiv()

        exported, collapsed_fallback, last_err = _export_fbx_safe(out_fbx)
        if not exported or not os.path.exists(out_fbx):
            return {
                "work_id": work_id,
                "status": "export_failed",
                "turbo_count": turbo_count,
                "replaced_objects": replaced_objects,
                "collapsed_fallback": collapsed_fallback,
                "error": last_err or "FBX 导出失败",
            }

        return {
            "work_id": work_id,
            "status": "reexported",
            "turbo_count": turbo_count,
            "replaced_objects": replaced_objects,
            "collapsed_fallback": collapsed_fallback,
            "out_fbx": out_fbx,
        }
    except Exception as e:
        return {
            "work_id": work_id,
            "status": "error",
            "error": str(e),
            "traceback": traceback.format_exc(),
        }
    finally:
        try:
            rt.resetMaxFile(rt.name("noPrompt"))
        except Exception:
            pass


def main():
    manifest_path = os.environ.get("MAX_REEXPORT_MANIFEST", "")
    result_path = os.environ.get("MAX_REEXPORT_RESULT", "")
    quit_after = os.environ.get("MAX_REEXPORT_QUIT", "0") == "1"
    try:
        if not manifest_path or not os.path.exists(manifest_path):
            return

        with open(manifest_path, "r", encoding="utf-8") as f:
            tasks = json.load(f)

        results = [process_task(t) for t in tasks]

        if result_path:
            with open(result_path, "w", encoding="utf-8") as f:
                json.dump(results, f, ensure_ascii=False, indent=2)
    finally:
        if quit_after:
            try:
                rt.quitMax(rt.name("noPrompt"))
            except Exception:
                pass


if __name__ == "__main__":
    main()
