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
from typing import Any, Dict, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from core.config import settings
from core.data_loader import sync_disk_to_db
from core.logger import logger
from core.storage import get_storage
from tools.max_reexport_fbx import check_and_reexport_single_max, find_max_file_in_dir

WORKER_SCRIPT = SCRIPT_DIR / "_blender_onsite_worker.py"
MARKER = "__ONSITE_RENDER_JSON__:"


def _run_blender_onsite(final_fbx: str, draft_fbx: str, renders_dir: str, timeout_sec: int = 120) -> Dict[str, Any]:
    """底层调用 Blender 5.3 执行单次现场考察出图与几何体检"""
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
    ]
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
        return {"status": "error", "error": f"Blender 未输出渲染结果 (exit={proc.returncode})"}
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "error": f"现场考察渲染超时 ({timeout_sec}s)"}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def render_and_inspect_onsite(onsite_meta: Dict[str, Any], timeout_sec: int = 120) -> Dict[str, Any]:
    """
    调用 Blender 5.3 为单个学生的现场考察作品生成白模/线框多视角图并返回几何+演进指标。
    智能按需处理 TurboSmooth：
    - 若学生 FBX 三角面 <= 50%：直接使用学生原 FBX，不启动 3ds Max；
    - 若学生 FBX 缺失，或三角面 > 50%：检查对应 .max 是否含 TurboSmooth；
      未含 TurboSmooth 则不重复导出（沿用学生原 FBX）；
      含 TurboSmooth 则原地替换为 OpenSubdiv 重导四边面 FBX 后再渲染体检。
    """
    final_fbx = onsite_meta.get("final_fbx", "")
    draft_fbx = onsite_meta.get("draft_fbx", "")
    renders_dir = onsite_meta.get("renders_dir", "")

    final_dir = os.path.dirname(final_fbx) if final_fbx else (
        str(Path(renders_dir).parent / "final") if renders_dir else ""
    )
    max_file = find_max_file_in_dir(final_dir)

    # 优先使用已通过 3ds Max GUI 脚本（max_gui_batch_opensubdiv.py）生成的 *_opensubdiv.fbx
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

    # 情况 1：学生缺少终稿 FBX，但提交了 .max -> 尝试由 3ds Max 自动补导出（需启用 maxbatch_exe）
    if (not final_fbx or not os.path.exists(final_fbx)) and max_file and settings.MAXBATCH_EXE:
        logger.info(f"  [Max补导出] 缺失终稿 FBX，尝试从 {os.path.basename(max_file)} 自动导出...")
        reexp = check_and_reexport_single_max(max_file=max_file, existing_fbx="")
        if reexp.get("status") in ("reexported", "cached_reexport") and reexp.get("out_fbx"):
            final_fbx = reexp["out_fbx"]

    if not final_fbx or not os.path.exists(final_fbx):
        return {"status": "missing", "poly_count": 0, "error": "未找到终稿 .fbx 文件（仅交了 .max 或命名缺失）"}

    metrics = _run_blender_onsite(final_fbx, draft_fbx, renders_dir, timeout_sec=timeout_sec)
    if metrics.get("status") == "ok" and turbosmooth_replaced:
        metrics["turbosmooth_replaced"] = True

    # 情况 2：学生原 FBX 存在，但三角面 > 50% -> 若配置了 maxbatch_exe，则自动检测 .max 是否使用 TurboSmooth
    if (
        metrics.get("status") == "ok"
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
            new_metrics = _run_blender_onsite(reexp["out_fbx"], draft_fbx, renders_dir, timeout_sec=timeout_sec)
            if new_metrics.get("status") == "ok":
                new_metrics["turbosmooth_replaced"] = True
                new_metrics["turbosmooth_count"] = reexp.get("turbo_count", 0)
                new_metrics["original_tri_ratio"] = orig_tri
                metrics = new_metrics

    return metrics


def format_onsite_metrics_for_prompt(metrics: Optional[Dict[str, Any]], onsite_meta: Optional[Dict[str, Any]]) -> str:
    """将现场考察的初终稿提交规范 + 拓扑演进数据格式化给 LLM"""
    meta = onsite_meta or {}
    lines = ["【现场考察提交规范与初终稿演进核查（系统客观记录）】:"]
    lines.append(
        f"- 两次提交核查: 初稿zip={'✅已交' if meta.get('has_draft') else '❌缺失'} "
        f"(初稿FBX={'✅' if meta.get('draft_fbx') else '❌'}, 初稿MAX={'✅' if meta.get('has_draft_max') else '❌'}) | "
        f"终稿zip={'✅已交' if meta.get('has_final') else '❌缺失'} "
        f"(终稿FBX={'✅' if meta.get('final_fbx') else '❌'}, 终稿MAX={'✅' if meta.get('has_final_max') else '❌'})"
    )

    if not metrics or metrics.get("status") != "ok":
        err = (metrics or {}).get("error", "未执行几何体检")
        lines.append(f"- 终稿 FBX 体检: ⚠️ {err}")
        return "\n".join(lines)

    tri_warn = "（⚠️ 疑似导出时误勾选了三角化）" if metrics.get("tri_ratio", 0) > 85 else ""
    nm_warn = "（⚠️ 存在非流形边）" if metrics.get("non_manifold_edges", 0) > 0 else "（无非流形边）"
    lines.append(
        f"- 终稿几何体量: 网格对象 {metrics.get('mesh_count', 0)} 个 | 顶点 {metrics.get('vertex_count', 0):,} | "
        f"总面数 {metrics.get('poly_count', 0):,}"
    )
    lines.append(
        f"- 终稿拓扑构成: 四边面 {metrics.get('quad_ratio', 0)}% | 三角面 {metrics.get('tri_ratio', 0)}%{tri_warn} | "
        f"N-gon {metrics.get('ngon_ratio', 0)}% | 非流形边 {metrics.get('non_manifold_edges', 0)} 条{nm_warn}"
    )

    hidden_planes = metrics.get("hidden_ref_planes") or []
    if hidden_planes:
        lines.append(
            f"- 场景清理提示: ⚠️ 检测到疑似残留参考图底板 ({', '.join(hidden_planes)})，系统渲染白模时已自动隐藏以免遮挡主体。"
        )

    if metrics.get("turbosmooth_replaced"):
        lines.append(
            f"- 拓扑预处理说明: 检测到原 .max 使用了 TurboSmooth（{metrics.get('turbosmooth_count', 0)} 处）导致原 FBX 被三角化（原三角面 {metrics.get('original_tri_ratio', 0)}%），"
            f"系统已无损替换为 OpenSubdiv 重新导出，上方为还原后的真实四边面拓扑数据。"
        )

    if metrics.get("draft_status") == "ok":
        lines.append(
            f"- 初稿→终稿演进: 初稿 {metrics.get('draft_poly_count', 0):,} 面 ({metrics.get('draft_mesh_count', 0)} 对象) "
            f"→ 终稿 {metrics.get('poly_count', 0):,} 面 (净增 {metrics.get('poly_growth', 0):+,} 面)"
        )
    else:
        lines.append(f"- 初稿→终稿演进: 初稿 FBX 状态={metrics.get('draft_status', 'missing')}")

    return "\n".join(lines)


def batch_render_onsite(force: bool = False, max_workers: int = 2):
    """批量对所有现场考察作品执行解压 + Blender 5.3 自动渲染与几何演进体检"""
    sync_disk_to_db(tracks=["onsite"])
    storage = get_storage()
    works = storage.list_works(track="onsite")
    todo = [w for w in works if force or not w.get("fbx_metrics") or w["fbx_metrics"].get("status") != "ok"]
    logger.info(f"现场考察共 {len(works)} 人，待自动渲染与体检: {len(todo)} 人")
    if not todo:
        return

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {pool.submit(render_and_inspect_onsite, w.get("onsite_meta") or {}): w for w in todo}
        done = 0
        for fut in as_completed(fut_map):
            w = fut_map[fut]
            metrics = fut.result()
            storage.save_fbx_metrics(w["work_id"], metrics)
            done += 1
            logger.info(
                f"[{done}/{len(todo)}] {w['folder_name']} -> status={metrics.get('status')}, "
                f"polys={metrics.get('poly_count', 0)}, quad={metrics.get('quad_ratio', 0)}%, "
                f"draft_growth={metrics.get('poly_growth', 'N/A')}"
            )


if __name__ == "__main__":
    batch_render_onsite(force="--force" in sys.argv)
