# -*- coding: utf-8 -*-
"""
统一 3D 评分启动脚本 (CLI)

使用方式:
    python run_3d_scoring.py                        # 断点续跑全部轨道（个人 + 小组）
    python run_3d_scoring.py --track individual     # 仅评个人独立作品
    python run_3d_scoring.py --track group          # 仅评小组整合作品
    python run_3d_scoring.py --regrade              # 强制全部重评（保留数据库结构，重跑 AI 评分）
    python run_3d_scoring.py --inspect-only         # 仅执行 FBX 几何体检（不调用 LLM）
    python run_3d_scoring.py --export-json          # 导出当前 SQLite 数据为 JSON 快照
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.config import settings
from core.logger import logger
from core.storage import get_storage
from core.data_loader import sync_disk_to_db
from tools.inspect_fbx import batch_inspect_all
from tools.render_onsite_fbx import batch_render_onsite
from batch_grader.grader_app import run_batch


def main():
    parser = argparse.ArgumentParser(description="3D 作品三轨制自动评分 CLI")
    parser.add_argument("--track", choices=["all", "individual", "group", "onsite"], default="all", help="目标轨道")
    parser.add_argument("--work-id", default=None, help="仅重评指定 work_id")
    parser.add_argument("--regrade", action="store_true", help="强制重新评分")
    parser.add_argument("--skip-fbx", action="store_true", help="跳过 FBX 几何体检/自动渲染")
    parser.add_argument("--workers", type=int, default=None, help="LLM 并发线程数（覆盖 config.yaml llm_concurrency）")
    parser.add_argument("--inspect-only", action="store_true", help="仅同步目录并执行 FBX 体检/现场考察出图（不调用LLM）")
    parser.add_argument("--export-json", action="store_true", help="导出 JSON 快照备份")
    args = parser.parse_args()

    if args.export_json:
        sync_disk_to_db()
        get_storage().export_json_snapshot()
        return

    if args.inspect_only:
        if args.track in ("all", "onsite"):
            batch_render_onsite(force=args.regrade)
        if args.track in ("all", "individual", "group"):
            batch_inspect_all(force=args.regrade)
        return

    run_batch(
        track=args.track,
        work_id=args.work_id,
        regrade=args.regrade,
        skip_fbx=args.skip_fbx,
        max_workers=args.workers,
    )


if __name__ == "__main__":
    main()
