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

WORKER_SCRIPT = SCRIPT_DIR / "_blender_onsite_worker.py"
MARKER = "__ONSITE_RENDER_JSON__:"


def render_and_inspect_onsite(onsite_meta: Dict[str, Any], timeout_sec: int = 120) -> Dict[str, Any]:
    """调用 Blender 5.3 为单个学生的现场考察作品生成白模/线框多视角图并返回几何+演进指标"""
    blender_exe = settings.BLENDER_EXE
    if not blender_exe or not os.path.exists(blender_exe):
        return {"status": "skipped", "error": f"未找到 Blender: {blender_exe}"}

    final_fbx = onsite_meta.get("final_fbx", "")
    draft_fbx = onsite_meta.get("draft_fbx", "")
    renders_dir = onsite_meta.get("renders_dir", "")

    if not final_fbx or not os.path.exists(final_fbx):
        return {"status": "missing", "poly_count": 0, "error": "未找到终稿 .fbx 文件（仅交了 .max 或命名缺失）"}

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
