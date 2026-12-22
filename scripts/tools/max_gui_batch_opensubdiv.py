# -*- coding: utf-8 -*-
"""
3ds Max GUI 一键批处理脚本（在已打开且已授权的 3ds Max 2022 中运行）
使用方式：
  在 3ds Max 菜单栏点击：Scripting -> Run Script... -> 选择本文件即可。

行为逻辑：
1. 扫描 CACHE_ROOT 下所有学生的 final/*.max（可通过 TARGET_STUDENT_ID 限定单人，留空为全班批量）
2. 只读加载 .max（绝不覆盖学生原 .max 文件），检测场景中是否使用了 TurboSmooth 修改器
3. 若未使用 TurboSmooth 且已有学生 .fbx -> 直接跳过，不重复导出
4. 若使用了 TurboSmooth（或缺失 .fbx） -> 原地将所有 TurboSmooth 替换为 OpenSubdiv（保留细分等级），
   关闭 Triangulate 导出为 *_opensubdiv.fbx，后续运行评分脚本时会自动优先识别该文件。
"""

import os
from pathlib import Path
from pymxs import runtime as rt

# ==================== 配置区 ====================
CACHE_ROOT = r"Z:\学生文件\考试学生答卷\2026-2027上\三维建模技术\result\onsite_cache"
# 仅测单人时填写学号（如 "124722026094"）；批量处理全班时设为 ""
TARGET_STUDENT_ID = "124722026094"
# ===============================================


def _count_turbosmooth() -> int:
    cnt = 0
    for obj in list(rt.objects):
        try:
            for m in obj.modifiers:
                if rt.classOf(m) == rt.TurboSmooth:
                    cnt += 1
        except Exception:
            continue
    return cnt


def _replace_turbosmooth_with_opensubdiv() -> tuple[int, int]:
    turbo_count = 0
    replaced_objs = 0
    for obj in list(rt.objects):
        try:
            mods = obj.modifiers
            n = len(mods)
        except Exception:
            continue
        if n == 0:
            continue
        had = False
        for idx in range(1, n + 1):
            try:
                m = obj.modifiers[idx - 1]
                if rt.classOf(m) == rt.TurboSmooth:
                    turbo_count += 1
                    had = True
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
                    rt.addModifier(obj, osd, before=idx - 1)
                    rt.deleteModifier(obj, idx + 1)
            except Exception:
                continue
        if had:
            replaced_objs += 1
    return turbo_count, replaced_objs


def _configure_fbx_exporter():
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


def run_batch():
    root = Path(CACHE_ROOT)
    if not root.exists():
        print(f"[ERROR] 目录不存在: {CACHE_ROOT}")
        return

    folders = sorted([p for p in root.iterdir() if p.is_dir()])
    if TARGET_STUDENT_ID:
        folders = [p for p in folders if TARGET_STUDENT_ID in p.name]

    print(f"=== 开始扫描现场考察缓存，共 {len(folders)} 个目录 ===")
    skipped = 0
    exported = 0
    failed = 0

    for folder in folders:
        final_dir = folder / "final"
        if not final_dir.is_dir():
            continue
        max_files = sorted(
            [f for f in final_dir.iterdir() if f.is_file() and f.suffix.lower() == ".max" and not f.name.startswith("~$")],
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if not max_files:
            continue

        max_file = max_files[0]
        existing_fbx = [
            f for f in final_dir.iterdir()
            if f.is_file() and f.suffix.lower() == ".fbx" and not f.name.lower().endswith("_opensubdiv.fbx")
        ]
        out_fbx = final_dir / f"{max_file.stem.rstrip('.')}_opensubdiv.fbx"

        print(f"\n[检查] {folder.name} -> {max_file.name}")
        try:
            rt.resetMaxFile(rt.name("noPrompt"))
            if not rt.loadMaxFile(str(max_file), useFileUnits=True, quiet=True):
                print("  [失败] 无法加载 .max 文件")
                failed += 1
                continue

            t_cnt = _count_turbosmooth()
            if t_cnt == 0 and existing_fbx:
                print("  [跳过] 未使用 TurboSmooth，保持学生原 FBX，无需重复导出。")
                skipped += 1
                continue

            if t_cnt > 0:
                t_cnt, obj_cnt = _replace_turbosmooth_with_opensubdiv()
                print(f"  [替换] 已将 {obj_cnt} 个对象上的 {t_cnt} 处 TurboSmooth 替换为 OpenSubdiv")
            else:
                print("  [补导出] 学生未提交 FBX，直接从 .max 导出四边面 FBX")

            _configure_fbx_exporter()
            ok = rt.exportFile(str(out_fbx), rt.name("noPrompt"), selectedOnly=False, using=rt.FBXEXP)
            if ok and out_fbx.exists():
                print(f"  [完成] 已导出: {out_fbx.name}")
                exported += 1
            else:
                print("  [失败] FBX 导出失败")
                failed += 1
        except Exception as e:
            print(f"  [异常] {e}")
            failed += 1

    rt.resetMaxFile(rt.name("noPrompt"))
    print(f"\n=== 处理完成: 替换导出={exported}, 跳过(无TurboSmooth)={skipped}, 失败={failed} ===")


run_batch()
