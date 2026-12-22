# -*- coding: utf-8 -*-
"""
FBX 自动化几何与拓扑体检调度器
使用本机 Blender Headless 解析学生提交的未三角化 .fbx，提取客观建模指标。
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
from core.data_loader import find_fbx_files, sync_disk_to_db
from core.logger import logger
from core.storage import get_storage

WORKER_SCRIPT = SCRIPT_DIR / "_blender_fbx_worker.py"
MARKER = "__FBX_METRICS_JSON__:"


def inspect_single_fbx(fbx_path: str, timeout_sec: int = 90) -> Dict[str, Any]:
    """调用 Blender Headless 检查单个 FBX 文件"""
    blender_exe = settings.BLENDER_EXE
    if not blender_exe or not os.path.exists(blender_exe):
        return {"status": "skipped", "error": f"未找到 Blender 可执行文件: {blender_exe}"}
    if not fbx_path or not os.path.exists(fbx_path):
        return {"status": "missing", "error": "未提交 .fbx 文件"}

    cmd = [
        blender_exe,
        "--background",
        "--factory-startup",
        "--python",
        str(WORKER_SCRIPT),
        "--",
        fbx_path,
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
                payload = line.split(MARKER, 1)[1].strip()
                data = json.loads(payload)
                data["fbx_file"] = os.path.basename(fbx_path)
                data["fbx_size_mb"] = round(os.path.getsize(fbx_path) / (1024 * 1024), 2)
                return data
        return {
            "status": "error",
            "fbx_file": os.path.basename(fbx_path),
            "error": f"Blender 未返回体检数据 (exit={proc.returncode})",
        }
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "fbx_file": os.path.basename(fbx_path), "error": f"体检超时({timeout_sec}s)"}
    except Exception as e:
        return {"status": "error", "fbx_file": os.path.basename(fbx_path), "error": str(e)}


def inspect_work_folder(folder_path: str) -> Dict[str, Any]:
    """查找作品目录中的 .fbx 并执行体检"""
    fbx_list = find_fbx_files(folder_path)
    if not fbx_list:
        return {"status": "missing", "poly_count": 0, "error": "未按要求提交 .fbx 通用格式导出文件"}
    return inspect_single_fbx(fbx_list[0])


def format_fbx_metrics_for_prompt(metrics: Optional[Dict[str, Any]]) -> str:
    """将 FBX 体检结果格式化为客观事实文本，供 LLM 评分参考"""
    if not metrics:
        return "【FBX 客观几何体检】: 尚未执行体检。"
    status = metrics.get("status")
    if status == "missing":
        return (
            "【FBX 客观几何体检】: ❌ 未检测到学生按要求导出的 .fbx 文件。"
            "请在「文档规范」维度适当扣分（工程导出不完整）。"
        )
    if status != "ok":
        return f"【FBX 客观几何体检】: ⚠️ 体检异常（{metrics.get('error', '未知错误')}），请结合线框图与UV图综合评判。"

    dims = metrics.get("dimensions_m", [0, 0, 0])
    uv_status = "全部网格均有 UV 通道" if metrics.get("has_uv") else f"有 {metrics.get('uv_missing_meshes', 0)} 个网格缺少 UV 通道"
    tri_warn = "（⚠️ 疑似导出时误勾选了三角化或为粗糙 AI 生成三角网）" if metrics.get("tri_ratio", 0) > 85 else ""
    ngon_warn = "（⚠️ 存在较多 N-gon 多边面）" if metrics.get("ngon_ratio", 0) > 10 else ""
    nm_warn = "（⚠️ 存在非流形边拓扑错误）" if metrics.get("non_manifold_edges", 0) > 0 else "（无非流形边）"

    return (
        f"【FBX 客观几何体检（Blender 自动化解析真实数据）】:\n"
        f"- 文件名: {metrics.get('fbx_file', 'N/A')} ({metrics.get('fbx_size_mb', 0)} MB)\n"
        f"- 网格对象数: {metrics.get('mesh_count', 0)} | 总顶点数: {metrics.get('vertex_count', 0):,} | 总面数: {metrics.get('poly_count', 0):,}\n"
        f"- 拓扑构成: 四边面 {metrics.get('quad_ratio', 0)}% ({metrics.get('quad_count', 0):,}) / "
        f"三角面 {metrics.get('tri_ratio', 0)}% ({metrics.get('tri_count', 0):,}){tri_warn} / "
        f"N-gon {metrics.get('ngon_ratio', 0)}% ({metrics.get('ngon_count', 0):,}){ngon_warn}\n"
        f"- 拓扑健康度: 非流形边 {metrics.get('non_manifold_edges', 0)} 条{nm_warn} | 孤立顶点 {metrics.get('loose_verts', 0)} 个\n"
        f"- UV 与材质: {uv_status} | 材质数 {metrics.get('material_count', 0)}\n"
        f"- 世界空间包围盒尺寸 (X×Y×Z 米): {dims[0]}m × {dims[1]}m × {dims[2]}m"
    )


def batch_inspect_all(force: bool = False, max_workers: int = 2):
    """对数据库中所有作品批量执行 FBX 几何体检"""
    sync_disk_to_db()
    storage = get_storage()
    works = storage.list_works()
    todo = [w for w in works if force or not w.get("fbx_metrics")]
    logger.info(f"共 {len(works)} 个作品，待执行 FBX 几何体检: {len(todo)} 个")
    if not todo:
        return

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_map = {pool.submit(inspect_work_folder, w["folder_path"]): w for w in todo}
        done = 0
        for fut in as_completed(fut_map):
            w = fut_map[fut]
            metrics = fut.result()
            storage.save_fbx_metrics(w["work_id"], metrics)
            done += 1
            logger.info(
                f"[{done}/{len(todo)}] {w['work_id']} -> status={metrics.get('status')}, "
                f"polys={metrics.get('poly_count', 0)}, quad={metrics.get('quad_ratio', 0)}%"
            )


if __name__ == "__main__":
    force_flag = "--force" in sys.argv
    batch_inspect_all(force=force_flag)
