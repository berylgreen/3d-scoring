# -*- coding: utf-8 -*-
import os
import sys
from pathlib import Path
from dotenv import load_dotenv
import yaml

from core.rubric import load_rubric, RubricConfig


class Settings:
    """项目全局配置 (单例模式)"""

    def __init__(self):
        # 项目根目录 (scripts/core/config.py -> 上溯3层)
        self.PROJECT_ROOT = Path(__file__).parent.parent.parent.resolve()

        # 确保 scripts 目录在 sys.path 中
        scripts_dir = str(self.PROJECT_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        # 加载 .env 文件
        env_path = self.PROJECT_ROOT / "scripts" / ".env"
        if env_path.exists():
            load_dotenv(env_path, encoding="utf-8", override=True)

        # 加载根目录 config.yaml
        self.CONFIG_YAML_PATH = self.PROJECT_ROOT / "config.yaml"
        self.yaml_config = {}
        if self.CONFIG_YAML_PATH.exists():
            with open(self.CONFIG_YAML_PATH, "r", encoding="utf-8") as f:
                self.yaml_config = yaml.safe_load(f) or {}

        def get_cfg(key: str, default=None):
            val = self.yaml_config.get(key.lower())
            if val is not None:
                return val
            return os.getenv(key, default)

        # =====================
        # Rubric 评分配置集
        # =====================
        self.RUBRIC_PROFILE = str(get_cfg("RUBRIC_PROFILE", "modeling_2026_fall")).strip()
        self.RUBRIC: RubricConfig = load_rubric(self.PROJECT_ROOT, self.RUBRIC_PROFILE)

        # 允许 config.yaml 直接覆盖权重系数
        if "bonus_weight" in self.yaml_config and self.yaml_config["bonus_weight"] is not None:
            self.RUBRIC.formula["bonus_weight"] = float(self.yaml_config["bonus_weight"])
        if "onsite_weight" in self.yaml_config and self.yaml_config["onsite_weight"] is not None:
            self.RUBRIC.formula["onsite_weight"] = float(self.yaml_config["onsite_weight"])

        # 向后兼容属性
        self.COURSE_TYPE = self.RUBRIC.course_type
        self.GRADING_MODE = "dual_track" if self.RUBRIC.is_dual_track else str(get_cfg("GRADING_MODE", "group")).lower()

        # =====================
        # 路径配置
        # =====================
        data_dir_raw = str(get_cfg("DATA_DIR", "data"))
        data_dir_path = Path(data_dir_raw)
        if data_dir_path.is_absolute():
            # 保留映射盘符 (如 Z:\...)，避免 .resolve() 展开为 UNC 路径触发 Python 3.13 SMB mkdir WinError 183
            self.DATA_DIR = Path(os.path.normpath(str(data_dir_path)))
        else:
            self.DATA_DIR = (self.PROJECT_ROOT / data_dir_path).resolve()

        # 三轨作品目录（来自 Rubric 配置）
        self.INDIVIDUAL_WORKS_DIR = self.DATA_DIR / self.RUBRIC.directories.get("individual", "期末作品/个人作品")
        self.GROUP_WORKS_DIR = self.DATA_DIR / self.RUBRIC.directories.get("group", "期末作品/小组作品")
        self.ONSITE_WORKS_DIR = self.DATA_DIR / self.RUBRIC.directories.get("onsite", "现场考察")
        # 兼容旧版单目录引用
        self.WORKS_ROOT_DIR = self.DATA_DIR / "作品"

        self.RESULT_DIR = self.DATA_DIR / "result"
        self.ONSITE_CACHE_DIR = self.RESULT_DIR / "onsite_cache"
        self.LOG_FILE = self.RESULT_DIR / "grading.log"
        self.THUMBNAIL_CACHE_DIR = self.DATA_DIR / "thumbnail_cache"
        self.DB_PATH = self.RESULT_DIR / "scoring.db"
        self.GRADING_RESULTS_JSON = self.RESULT_DIR / "grading_results.json"

        # 自动在 RESULT_DIR 下寻找 Excel 文件 (排除隐藏临时文件 ~$...)
        self.EXCEL_FILENAME = None
        self.EXCEL_PATH = None
        if self.RESULT_DIR.exists():
            for f in self.RESULT_DIR.glob("*.xlsx"):
                if not f.name.startswith("~$"):
                    self.EXCEL_FILENAME = f.name
                    self.EXCEL_PATH = f
                    break
        if not self.EXCEL_FILENAME:
            self.EXCEL_FILENAME = "评分记录表.xlsx"
            self.EXCEL_PATH = self.RESULT_DIR / self.EXCEL_FILENAME

        # =====================
        # Blender 与评分行为配置
        # =====================
        self.BLENDER_EXE = str(get_cfg(
            "BLENDER_EXE",
            r"C:\Program Files\Blender Foundation\Blender 5.3\blender.exe"
        ))
        self.MAXBATCH_EXE = str(get_cfg(
            "MAXBATCH_EXE",
            r"D:\Program Files\Autodesk\3ds Max 2022\3dsmaxbatch.exe"
        ))

        enable_llm_val = get_cfg("ENABLE_LLM_GRADING", True)
        if isinstance(enable_llm_val, str):
            self.ENABLE_LLM_GRADING = enable_llm_val.lower() == "true"
        else:
            self.ENABLE_LLM_GRADING = bool(enable_llm_val)

        self.API_DELAY_SECONDS = int(get_cfg("API_DELAY_SECONDS", 1))
        self.LLM_CONCURRENCY = max(1, int(get_cfg("LLM_CONCURRENCY", 5)))
        self.BLENDER_CONCURRENCY = max(1, int(get_cfg("BLENDER_CONCURRENCY", 3)))
        self.VIDEO_EXTENSIONS = [".mkv", ".mp4", ".mov", ".avi"]

        # =====================
        # Web 安全配置
        # =====================
        self.WEB_HOST = str(get_cfg("WEB_HOST", "127.0.0.1"))
        self.WEB_PORT = int(get_cfg("WEB_PORT", 5000))
        web_debug_val = get_cfg("WEB_DEBUG", False)
        if isinstance(web_debug_val, str):
            self.WEB_DEBUG = web_debug_val.lower() == "true"
        else:
            self.WEB_DEBUG = bool(web_debug_val)

        # =====================
        # 项目子目录（修复历史目录名残留）
        # =====================
        self.SCRIPTS_DIR = self.PROJECT_ROOT / "scripts"
        self.BATCH_GRADER_DIR = self.SCRIPTS_DIR / "batch_grader"
        self.WEB_DIR = self.PROJECT_ROOT / "web"

    def get_allowed_roots(self) -> list[Path]:
        """返回允许 Web 端 os.startfile 访问的目录白名单（同时兼容盘符与 UNC 展开路径）"""
        roots = []
        for p in (self.DATA_DIR, self.INDIVIDUAL_WORKS_DIR, self.GROUP_WORKS_DIR, self.ONSITE_WORKS_DIR, self.WORKS_ROOT_DIR):
            roots.append(Path(os.path.normpath(str(p))))
            try:
                roots.append(p.resolve())
            except Exception:
                pass
        return roots


# 全局单例
settings = Settings()
