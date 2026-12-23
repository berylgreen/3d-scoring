# -*- coding: utf-8 -*-
"""
3ds Max 批处理调度器：检测 .max 中的 TurboSmooth 修改器，
仅在使用了 TurboSmooth（或缺失 FBX）时将其替换为 OpenSubdiv 并重新导出四边面 FBX；
未使用 TurboSmooth 时保留学生原 FBX，避免重复导出。
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from core.config import settings
from core.logger import logger

WORKER_SCRIPT = Path(__file__).resolve().parent / "_max_turbosmooth_worker.py"


def find_max_file_in_dir(directory: str) -> str:
    """在指定目录中查找最大的 .max 源文件"""
    if not directory or not os.path.isdir(directory):
        return ""
    candidates = []
    for fn in os.listdir(directory):
        if fn.startswith("~$"):
            continue
        if fn.lower().endswith(".max"):
            full = os.path.join(directory, fn)
            if os.path.isfile(full):
                candidates.append(full)
    if not candidates:
        return ""
    candidates.sort(key=lambda p: os.path.getsize(p), reverse=True)
    return candidates[0]


def batch_check_and_reexport_max(tasks: List[Dict[str, Any]], timeout_sec: int = 300) -> List[Dict[str, Any]]:
    """
    在单次 3dsmaxbatch.exe 会话中批量检测并按需重导 FBX。
    每个 task: {"work_id": str, "max_file": str, "out_fbx": str, "has_existing_fbx": bool}
    """
    maxbatch_exe = settings.MAXBATCH_EXE
    if not maxbatch_exe or not os.path.exists(maxbatch_exe):
        return [{"work_id": t.get("work_id", ""), "status": "no_maxbatch"} for t in tasks]

    if not tasks:
        return []

    with tempfile.TemporaryDirectory(prefix="max_reexport_") as tmpdir:
        manifest_path = os.path.join(tmpdir, "manifest.json")
        result_path = os.path.join(tmpdir, "result.json")
        # 3dsmaxbatch.exe 传参给 -mxs 时不支持中文路径，将 worker 复制到纯 ASCII 临时目录执行
        ascii_worker = os.path.join(tmpdir, "_max_turbosmooth_worker.py")
        shutil.copy2(str(WORKER_SCRIPT), ascii_worker)

        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(tasks, f, ensure_ascii=False, indent=2)

        env = os.environ.copy()
        env["MAX_REEXPORT_MANIFEST"] = manifest_path
        env["MAX_REEXPORT_RESULT"] = result_path

        exe_name = os.path.basename(maxbatch_exe).lower()
        if exe_name == "3dsmax.exe":
            env["MAX_REEXPORT_QUIT"] = "1"
            mxs_expr = f'(python.ExecuteFile @"{ascii_worker}")'
            cmd = [maxbatch_exe, "-q", "-silent", "-mxs", mxs_expr]
        else:
            cmd = [maxbatch_exe, ascii_worker, "-dm", "on", "-v", "3"]
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
            if os.path.exists(result_path):
                with open(result_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            err_tail = (proc.stderr or proc.stdout or "")[-400:]
            logger.warning(f"3dsmaxbatch 未生成结果文件 (exit={proc.returncode}): {err_tail}")
            return [{"work_id": t.get("work_id", ""), "status": "error", "error": f"exit={proc.returncode}"} for t in tasks]
        except subprocess.TimeoutExpired:
            return [{"work_id": t.get("work_id", ""), "status": "timeout"} for t in tasks]
        except Exception as e:
            return [{"work_id": t.get("work_id", ""), "status": "error", "error": str(e)} for t in tasks]


def check_and_reexport_single_max(
    max_file: str,
    existing_fbx: str = "",
    out_fbx: str = "",
    force: bool = False,
    timeout_sec: int = 180,
) -> Dict[str, Any]:
    """
    检测单个 .max 文件是否使用 TurboSmooth：
    - 未使用且 existing_fbx 存在 -> 返回 status='skipped_no_turbosmooth'
    - 使用了 TurboSmooth（或无 existing_fbx） -> 替换为 OpenSubdiv 并导出到 out_fbx
    """
    if not max_file or not os.path.exists(max_file):
        return {"status": "missing_max", "turbo_count": 0}

    if not out_fbx:
        base_dir = os.path.dirname(max_file)
        stem = Path(max_file).stem.rstrip(".")
        out_fbx = os.path.join(base_dir, f"{stem}_opensubdiv.fbx")

    if not force and os.path.exists(out_fbx) and os.path.getmtime(out_fbx) >= os.path.getmtime(max_file):
        return {"status": "cached_reexport", "out_fbx": out_fbx}

    results = batch_check_and_reexport_max(
        [
            {
                "work_id": os.path.basename(max_file),
                "max_file": max_file,
                "out_fbx": out_fbx,
                "has_existing_fbx": bool(existing_fbx and os.path.exists(existing_fbx)),
            }
        ],
        timeout_sec=timeout_sec,
    )
    return results[0] if results else {"status": "error"}


def export_fbx_from_max(
    max_file: str,
    out_fbx: str = "",
    timeout_sec: int = 180,
) -> Dict[str, Any]:
    """
    强制调用 3ds Max 从指定 .max 源文件导出四边面 FBX：
    - 无论目录是否已有 FBX、场景是否含 TurboSmooth，均执行导出；
    - 若场景含 TurboSmooth，自动原地替换为 OpenSubdiv 并关闭 Triangulate；
    - 默认输出为同目录 `<stem>_opensubdiv.fbx`，绝不覆盖学生原始提交文件。
    """
    if not max_file or not os.path.exists(max_file):
        return {"status": "missing_max", "error": "未找到可用的 .max 源文件"}

    maxbatch_exe = settings.MAXBATCH_EXE
    if not maxbatch_exe or not os.path.exists(maxbatch_exe):
        return {
            "status": "no_maxbatch",
            "error": f"未找到 3ds Max 可执行文件，请检查 config.yaml 中的 maxbatch_exe: {maxbatch_exe}",
        }

    if not out_fbx:
        base_dir = os.path.dirname(max_file)
        stem = Path(max_file).stem.rstrip(".")
        out_fbx = os.path.join(base_dir, f"{stem}_opensubdiv.fbx")

    results = batch_check_and_reexport_max(
        [
            {
                "work_id": os.path.basename(max_file),
                "max_file": max_file,
                "out_fbx": out_fbx,
                "has_existing_fbx": False,
            }
        ],
        timeout_sec=timeout_sec,
    )
    res = results[0] if results else {"status": "error", "error": "3ds Max 未返回执行结果"}
    res.setdefault("max_file", max_file)
    return res
