# -*- coding: utf-8 -*-
"""
现场考察 FBX 自动多视角白模/线框渲染 + 初终稿演进体检调度器
"""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from core.config import settings
from core.data_loader import sync_disk_to_db
from core.logger import logger
from core.storage import get_storage
from tools.max_reexport_fbx import (
    batch_check_and_reexport_max,
    check_and_reexport_single_max,
    find_max_file_in_dir,
)

WORKER_SCRIPT = SCRIPT_DIR / "_blender_onsite_worker.py"
MARKER = "__ONSITE_RENDER_JSON__:"


def _run_blender_onsite(
    final_fbx: str,
    draft_fbx: str,
    renders_dir: str,
    timeout_sec: int = 120,
    enable_clean: bool = True,
    metrics_only: bool = False,
) -> Dict[str, Any]:
    """底层调用 Blender 5.3 执行单次现场考察出图与几何体检（支持 metrics_only 仅刷新指标）"""
    blender_exe = settings.BLENDER_EXE
    if not blender_exe or not os.path.exists(blender_exe):
        return {"status": "skipped", "error": f"未找到 Blender: {blender_exe}"}

    cmd = [
        blender_exe,
        "--background",
        "--factory-startup",
        "--python",
        str(WORKER_SCRIPT),
        "--",
        final_fbx,
        draft_fbx or "",
        renders_dir,
        "1" if enable_clean else "0",
        "1" if metrics_only else "0",
    ]
    last_err = {"status": "error", "error": "Blender 执行失败"}
    for attempt in range(2):
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            for line in proc.stdout.splitlines():
                if MARKER in line:
                    return json.loads(line.split(MARKER, 1)[1].strip())
            last_err = {"status": "error", "error": f"Blender 未输出渲染结果 (exit={proc.returncode})"}
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "error": f"现场考察渲染超时 ({timeout_sec}s)"}
        except Exception as e:
            last_err = {"status": "error", "error": str(e)}
    return last_err


def render_and_inspect_onsite(
    onsite_meta: Dict[str, Any],
    timeout_sec: int = 120,
    allow_max_reexport: bool = True,
    enable_clean: bool = True,
    metrics_only: bool = False,
) -> Dict[str, Any]:
    """
    调用 Blender 5.3 为单个学生的现场考察作品生成白模/线框多视角图并返回几何+演进指标。
    智能按需处理 TurboSmooth：
    - 若学生 FBX 三角面 <= 50%：直接使用学生原 FBX，不启动 3ds Max；
    - 若学生 FBX 缺失，或三角面 > 50%：当 allow_max_reexport=True 时检查对应 .max 是否含 TurboSmooth；
      批量模式下由 batch_render_onsite 统一将候选 .max 打包进单次 3ds Max 会话处理，避免反复冷启动。
    """
    final_fbx = onsite_meta.get("final_fbx", "")
    # 有终稿时不再额外渲染/解析初稿（缺终稿时 collect_onsite_works_from_disk 已自动以初稿兜底作为 final_fbx）
    draft_fbx = ""
    renders_dir = onsite_meta.get("renders_dir", "")

    final_dir = os.path.dirname(final_fbx) if final_fbx else (
        str(Path(renders_dir).parent / "final") if renders_dir else ""
    )
    max_file = find_max_file_in_dir(final_dir)

    # 优先使用已通过 3ds Max 生成的 *_opensubdiv.fbx
    turbosmooth_replaced = False
    if final_dir and os.path.isdir(final_dir):
        osd_candidates = [
            os.path.join(final_dir, fn)
            for fn in os.listdir(final_dir)
            if fn.lower().endswith("_opensubdiv.fbx")
        ]
        if osd_candidates:
            osd_candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            final_fbx = osd_candidates[0]
            turbosmooth_replaced = True
            logger.info(f"  [OpenSubdiv缓存] 命中已转换四边面 FBX: {os.path.basename(final_fbx)}")

    # 情况 1：学生缺少终稿 FBX，但提交了 .max -> 单人模式下自动补导出
    if allow_max_reexport and (not final_fbx or not os.path.exists(final_fbx)) and max_file and settings.MAXBATCH_EXE:
        logger.info(f"  [Max补导出] 缺失终稿 FBX，尝试从 {os.path.basename(max_file)} 自动导出...")
        reexp = check_and_reexport_single_max(max_file=max_file, existing_fbx="")
        if reexp.get("status") in ("reexported", "cached_reexport") and reexp.get("out_fbx"):
            final_fbx = reexp["out_fbx"]

    if not final_fbx or not os.path.exists(final_fbx):
        return {"status": "missing", "poly_count": 0, "error": "未找到终稿 .fbx 文件（仅交了 .max 或命名缺失）"}

    metrics = _run_blender_onsite(
        final_fbx,
        draft_fbx,
        renders_dir,
        timeout_sec=timeout_sec,
        enable_clean=enable_clean,
        metrics_only=metrics_only,
    )
    if metrics.get("status") == "ok" and turbosmooth_replaced:
        metrics["turbosmooth_replaced"] = True

    # 情况 2：学生原 FBX 存在，但三角面 > 50% -> 单人模式下自动检测 .max 是否使用 TurboSmooth
    if (
        allow_max_reexport
        and metrics.get("status") == "ok"
        and metrics.get("tri_ratio", 0) > 50.0
        and max_file
        and settings.MAXBATCH_EXE
        and not final_fbx.lower().endswith("_opensubdiv.fbx")
    ):
        orig_tri = metrics.get("tri_ratio", 0)
        logger.info(f"  [TurboSmooth检测] 原 FBX 三角面 {orig_tri}% > 50%，检测 {os.path.basename(max_file)} ...")
        reexp = check_and_reexport_single_max(max_file=max_file, existing_fbx=final_fbx)
        st = reexp.get("status")
        if st == "skipped_no_turbosmooth":
            logger.info("  [TurboSmooth检测] 未使用 TurboSmooth，保持学生原 FBX，无需重复导出。")
        elif st in ("reexported", "cached_reexport") and reexp.get("out_fbx") and os.path.exists(reexp["out_fbx"]):
            logger.info(
                f"  [TurboSmooth替换] 已将 {reexp.get('turbo_count', '?')} 处 TurboSmooth 替换为 OpenSubdiv，"
                f"重新执行 Blender 体检与出图..."
            )
            new_metrics = _run_blender_onsite(reexp["out_fbx"], draft_fbx, renders_dir, timeout_sec=timeout_sec, enable_clean=enable_clean)
            if new_metrics.get("status") == "ok":
                new_metrics["turbosmooth_replaced"] = True
                new_metrics["turbosmooth_count"] = reexp.get("turbo_count", 0)
                new_metrics["original_tri_ratio"] = orig_tri
                metrics = new_metrics

    return metrics


def format_onsite_metrics_for_prompt(metrics: Optional[Dict[str, Any]], onsite_meta: Optional[Dict[str, Any]]) -> str:
    """将现场考察的提交规范 + 终稿拓扑数据格式化给 LLM（有终稿时不再检查初稿）"""
    meta = onsite_meta or {}
    has_final = bool(meta.get("has_final", True))
    lines = ["【现场考察提交规范与拓扑体检核查（系统客观记录）】:"]
    if has_final:
        lines.append(
            f"- 终稿提交核查: 终稿zip=✅已交 "
            f"(终稿FBX={'✅' if meta.get('final_fbx') else '❌'}, 终稿工程源文件={'✅' if meta.get('has_final_max') else '❌'})"
        )
    else:
        lines.append(
            f"- 提交核查: ⚠️ 缺失终稿，当前视图基于初稿兜底渲染 "
            f"(FBX={'✅' if meta.get('final_fbx') else '❌'}, 工程源文件={'✅' if meta.get('has_final_max') else '❌'})"
        )

    if not metrics or metrics.get("status") != "ok":
        err = (metrics or {}).get("error", "未执行几何体检")
        lines.append(f"- FBX 体检: ⚠️ {err}")
        return "\n".join(lines)

    nm_warn = "（⚠️ 存在真实非流形边）" if metrics.get("non_manifold_edges", 0) > 0 else "（无非流形边）"
    boundary_note = f" | 开放边界边 {metrics.get('boundary_edges', 0)} 条（普通未封口边，不作扣分依据）" if "boundary_edges" in metrics else ""
    lines.append(
        f"- 终稿几何体量: 网格对象 {metrics.get('mesh_count', 0)} 个 | 顶点 {metrics.get('vertex_count', 0):,} | "
        f"总面数 {metrics.get('poly_count', 0):,}"
    )
    lines.append(
        f"- 终稿拓扑构成: 四边面 {metrics.get('quad_ratio', 0)}% | 三角面 {metrics.get('tri_ratio', 0)}%（仅作统计参考，不作扣分依据） | "
        f"N-gon {metrics.get('ngon_ratio', 0)}% | 非流形边 {metrics.get('non_manifold_edges', 0)} 条{nm_warn}{boundary_note}"
    )

    hidden_outliers = metrics.get("hidden_outliers") or []
    if hidden_outliers:
        lines.append(
            f"- 场景清理提示(离群物体): ⚠️ 检测到远离主体或坐标异常的孤立物体 ({', '.join(hidden_outliers[:8])})，系统渲染白模时已自动隐藏以免拉远镜头。"
        )

    hidden_planes = metrics.get("hidden_ref_planes") or []
    if hidden_planes:
        lines.append(
            f"- 场景清理提示(参考底板): ⚠️ 检测到疑似残留参考图底板 ({', '.join(hidden_planes[:8])})，系统渲染白模时已自动隐藏以免遮挡主体。"
        )

    if metrics.get("turbosmooth_replaced"):
        lines.append(
            f"- 拓扑预处理说明: 检测到原 .max 使用了 TurboSmooth（{metrics.get('turbosmooth_count', 0)} 处）导致原 FBX 被三角化（原三角面 {metrics.get('original_tri_ratio', 0)}%），"
            f"系统已无损替换为 OpenSubdiv 重新导出，上方为还原后的真实四边面拓扑数据。"
        )

    return "\n".join(lines)


def batch_render_onsite(
    force: bool = False,
    max_workers: Optional[int] = None,
    target_works: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    两阶段批量预处理现场考察作品（极致消除 3ds Max 反复冷启动开销）：
    - 阶段 1：并发运行 Blender 初次渲染与几何体检（不逐人启动 3ds Max）
    - 阶段 2：将所有“缺 FBX 有 .max”或“tri_ratio > 50% 且未转换”的候选 .max 打包进
              **单次 3ds Max 会话** 连续扫描检测，仅对真正含 TurboSmooth 者替换为 OpenSubdiv 重导出
    - 阶段 3：仅对阶段 2 实际重导出的少数学生并发补跑 Blender 复检与出图
    """
    storage = get_storage()
    if target_works is None:
        sync_disk_to_db(tracks=["onsite"])
        works = storage.list_works(track="onsite")
    else:
        works = list(target_works)

    def _needs_render(w: Dict[str, Any]) -> bool:
        if force:
            return True
        m = w.get("fbx_metrics")
        if not m or m.get("status") != "ok":
            return True
        rdir = (w.get("onsite_meta") or {}).get("renders_dir", "")
        if rdir and not os.path.exists(os.path.join(rdir, "6_终稿另一侧视角白模.png")):
            return True
        return False

    todo = [w for w in works if _needs_render(w)]
    workers = max_workers or settings.BLENDER_CONCURRENCY
    logger.info(f"[现场批量预处理] 共 {len(works)} 人，待出图与体检: {len(todo)} 人 (Blender并发={workers})")
    results_map: Dict[str, Dict[str, Any]] = {}
    if not todo:
        return results_map

    # ---------------- 阶段 1：并发 Blender 初检与出图 ----------------
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fut_map = {
            pool.submit(render_and_inspect_onsite, w.get("onsite_meta") or {}, 120, False): w
            for w in todo
        }
        done = 0
        for fut in as_completed(fut_map):
            w = fut_map[fut]
            metrics = fut.result()
            storage.save_fbx_metrics(w["work_id"], metrics)
            results_map[w["work_id"]] = metrics
            done += 1
            logger.info(
                f"  [阶段1 Blender {done}/{len(todo)}] {w['folder_name']} -> "
                f"status={metrics.get('status')}, polys={metrics.get('poly_count', 0)}, "
                f"quad={metrics.get('quad_ratio', 0)}%, tri={metrics.get('tri_ratio', 0)}%"
            )

    # ---------------- 阶段 2：单会话 3ds Max 批量检测 TurboSmooth ----------------
    if settings.MAXBATCH_EXE and os.path.exists(settings.MAXBATCH_EXE):
        max_tasks: List[Dict[str, Any]] = []
        task_work_map: Dict[str, Dict[str, Any]] = {}
        orig_tri_map: Dict[str, float] = {}

        for w in todo:
            wid = w["work_id"]
            m = results_map.get(wid) or {}
            om = w.get("onsite_meta") or {}
            final_fbx = om.get("final_fbx", "")
            renders_dir = om.get("renders_dir", "")
            final_dir = os.path.dirname(final_fbx) if final_fbx else (
                str(Path(renders_dir).parent / "final") if renders_dir else ""
            )
            max_file = find_max_file_in_dir(final_dir)
            if not max_file:
                continue

            # 已有 *_opensubdiv.fbx 缓存的在阶段 1 已命中，无需再检测
            if m.get("turbosmooth_replaced"):
                continue

            missing_fbx = m.get("status") == "missing"
            high_tri = m.get("status") == "ok" and m.get("tri_ratio", 0) > 50.0
            if missing_fbx or high_tri:
                stem = Path(max_file).stem.rstrip(".")
                out_fbx = os.path.join(final_dir, f"{stem}_opensubdiv.fbx")
                max_tasks.append({
                    "work_id": wid,
                    "max_file": max_file,
                    "out_fbx": out_fbx,
                    "has_existing_fbx": bool(final_fbx and os.path.exists(final_fbx)),
                })
                task_work_map[wid] = w
                orig_tri_map[wid] = float(m.get("tri_ratio", 0))

        if max_tasks:
            logger.info(
                f"[阶段2 3ds Max 单会话批检] 共 {len(max_tasks)} 个高三角面/缺FBX候选，"
                f"仅启动 1 次 3ds Max 连续扫描 TurboSmooth..."
            )
            # 预留足够超时：基础冷启动 90s + 每个文件 15s
            batch_timeout = max(300, 90 + len(max_tasks) * 15)
            max_results = batch_check_and_reexport_max(max_tasks, timeout_sec=batch_timeout)

            reexported_items = [
                r for r in max_results
                if r.get("status") == "reexported" and r.get("out_fbx") and os.path.exists(r["out_fbx"])
            ]
            skipped_cnt = sum(1 for r in max_results if r.get("status") == "skipped_no_turbosmooth")
            logger.info(
                f"[阶段2 完成] 替换导出={len(reexported_items)} 人, "
                f"未用TurboSmooth跳过={skipped_cnt} 人, 总计={len(max_tasks)} 人"
            )

            # ---------------- 阶段 3：仅对替换成功的少数学生并发补跑 Blender ----------------
            if reexported_items:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    fut_map2 = {}
                    for r in reexported_items:
                        wid = r["work_id"]
                        w = task_work_map[wid]
                        om = w.get("onsite_meta") or {}
                        fut = pool.submit(
                            _run_blender_onsite,
                            r["out_fbx"],
                            "",
                            om.get("renders_dir", ""),
                            120,
                        )
                        fut_map2[fut] = (w, r)

                    done2 = 0
                    for fut in as_completed(fut_map2):
                        w, r = fut_map2[fut]
                        new_m = fut.result()
                        if new_m.get("status") == "ok":
                            new_m["turbosmooth_replaced"] = True
                            new_m["turbosmooth_count"] = r.get("turbo_count", 0)
                            new_m["original_tri_ratio"] = orig_tri_map.get(w["work_id"], 0.0)
                            storage.save_fbx_metrics(w["work_id"], new_m)
                            results_map[w["work_id"]] = new_m
                        done2 += 1
                        logger.info(
                            f"  [阶段3 Blender复检 {done2}/{len(reexported_items)}] {w['folder_name']} -> "
                            f"quad={new_m.get('quad_ratio', 0)}% (原tri={orig_tri_map.get(w['work_id'], 0)}%)"
                        )

    return results_map


if __name__ == "__main__":
    batch_render_onsite(force="--force" in sys.argv)
