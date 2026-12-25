# -*- coding: utf-8 -*-
"""
Rubric 配置加载与分数校验模块 (Single Source of Truth)
统一向批处理评分、Web 前端、Excel 导出提供维度定义、图片槽位和计分公式。
"""

from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml


def _round_half_up(value: float, ndigits: int = 0) -> float:
    """传统四舍五入，与 Excel ROUND() 行为保持 100% 一致，规避 Python 银行家舍入差异"""
    d = Decimal(str(value))
    q = Decimal("1") if ndigits == 0 else Decimal("1." + "0" * ndigits)
    return float(d.quantize(q, rounding=ROUND_HALF_UP))


class RubricConfig:
    """封装单个课程的 Rubric 配置"""

    def __init__(self, data: Dict[str, Any]):
        self.raw = data
        self.id: str = data.get("id", "modeling_2026_fall")
        self.name: str = data.get("name", self.id)
        self.scoring_architecture: str = data.get("scoring_architecture", "dual_track")
        self.course_type: str = data.get("course_type", "modeling")
        self.supports_video: bool = bool(data.get("supports_video", False))
        self.supports_fbx_inspect: bool = bool(data.get("supports_fbx_inspect", True))
        self.directories: Dict[str, str] = data.get("directories", {"individual": "个人作品", "group": "小组作品"})
        self.formula: Dict[str, Any] = data.get("formula", {})

    @property
    def is_dual_track(self) -> bool:
        return self.scoring_architecture in ("dual_track", "multi_track")

    @property
    def has_onsite_track(self) -> bool:
        return "onsite" in self.raw

    @property
    def onsite_weight(self) -> float:
        return float(self.formula.get("onsite_weight", 0.10))

    @property
    def individual_weight(self) -> float:
        return round(1.0 - self.onsite_weight, 4)

    @property
    def bonus_weight(self) -> float:
        return float(self.formula.get("bonus_weight", 0.10))

    @property
    def cap_total_score(self) -> Optional[float]:
        cap = self.formula.get("cap_total_score", 100)
        if cap is None or cap == 0:
            return None
        return float(cap)

    @property
    def default_member_factor(self) -> float:
        return float(self.formula.get("default_member_factor", 1.0))

    def get_track(self, track: str) -> Dict[str, Any]:
        """获取指定轨道配置 ('individual' | 'group')"""
        track_cfg = self.raw.get(track)
        if track_cfg is None:
            # 兼容只有单轨定义的旧配置
            return self.raw.get("group") or self.raw.get("individual") or {}
        return track_cfg

    def get_dimensions(self, track: str) -> List[Dict[str, Any]]:
        return self.get_track(track).get("dimensions", [])

    def get_image_slots(self, track: str) -> Dict[str, Any]:
        return self.get_track(track).get("image_slots", {
            "fixed_count": 4,
            "dynamic_extra": False,
            "labels": ["0_主参考图", "1_最终渲染", "2_线框检查", "3_UV展开"],
        })

    def get_doc_penalty(self, track: str) -> tuple[str, int]:
        t = self.get_track(track)
        return t.get("doc_penalty_key", "documentation"), int(t.get("doc_penalty_cap", 5))

    def build_json_schema_for_scores(self, track: str) -> Dict[str, Any]:
        """根据配置动态构建 LLM 结构化输出所需的 scores JSON Schema"""
        dims = self.get_dimensions(track)
        props = {}
        required = []
        for d in dims:
            props[d["key"]] = {"type": "integer"}
            required.append(d["key"])
        return {
            "type": "object",
            "properties": props,
            "required": required,
        }

    def validate_and_clamp_scores(
        self,
        track: str,
        raw_scores: Optional[Dict[str, Any]],
        strict: bool = False,
    ) -> Dict[str, int]:
        """
        强类型与边界裁剪，防止 LLM 输出超界分、负数或缺失维度。
        当 strict=True（AI 评分入库路径）时，若缺失任意维度或值非法，直接抛 ValueError 触发重试，严禁静默归零。
        """
        dims = self.get_dimensions(track)
        if not isinstance(raw_scores, dict):
            if strict:
                raise ValueError("LLM 返回的 scores 不是合法对象")
            raw_scores = {}

        cleaned: Dict[str, int] = {}
        missing_keys: List[str] = []
        invalid_keys: List[str] = []

        for d in dims:
            key = d["key"]
            max_val = int(d.get("max", 10))
            if key not in raw_scores or raw_scores.get(key) is None or raw_scores.get(key) == "":
                if strict:
                    missing_keys.append(key)
                    continue
                cleaned[key] = 0
                continue

            val = raw_scores.get(key)
            try:
                fval = float(val)
                if fval != fval or fval in (float("inf"), float("-inf")):
                    raise ValueError("non-finite")
                num = int(round(fval))
            except (TypeError, ValueError):
                if strict:
                    invalid_keys.append(f"{key}={val!r}")
                    continue
                num = 0
            cleaned[key] = max(0, min(max_val, num))

        if strict and (missing_keys or invalid_keys):
            err_parts = []
            if missing_keys:
                err_parts.append(f"缺失维度={missing_keys}")
            if invalid_keys:
                err_parts.append(f"非法分值={invalid_keys}")
            raise ValueError("LLM 评分结构不完整（拒绝静默归零）: " + "; ".join(err_parts))
        return cleaned

    def get_class_exam_config(self, class_name: str) -> Dict[str, Any]:
        """按班级名获取现场考察考题静态兜底配置（未命中时返回空字典，避免跨班错配）"""
        if not class_name:
            return {}
        exams = self.get_track("onsite").get("class_exams") or {}
        if class_name in exams:
            return dict(exams[class_name] or {})
        for k, v in exams.items():
            if k and k in class_name:
                return dict(v or {})
        return {}

    def compute_final_multi_score(
        self,
        individual_score: float,
        group_score: float = 0.0,
        onsite_score: float = 0.0,
        member_factor: float = 1.0,
        bonus_override: Optional[float] = None,
    ) -> Dict[str, float]:
        """
        三轨制期末总成绩计算（与 Excel ROUND() 严格一致）：
        期末 = min(cap, round(个人作品分 * (1 - onsite_weight) + 现场考察分 * onsite_weight + 小组附加分))
        """
        if bonus_override is not None:
            bonus = float(bonus_override)
        else:
            bonus = _round_half_up(float(group_score) * self.bonus_weight * float(member_factor), 2)

        w_on = self.onsite_weight if self.has_onsite_track else 0.0
        w_ind = 1.0 - w_on
        weighted_base = float(individual_score) * w_ind + float(onsite_score) * w_on
        raw_total = weighted_base + bonus
        rounded_total = _round_half_up(raw_total, 0)

        if self.cap_total_score is not None:
            final_score = min(self.cap_total_score, rounded_total)
        else:
            final_score = rounded_total

        return {
            "bonus_score": _round_half_up(bonus, 2),
            "weighted_base": _round_half_up(weighted_base, 2),
            "raw_total": _round_half_up(raw_total, 2),
            "final_score": int(final_score),
        }

    # 向后兼容别名
    def compute_final_dual_score(self, individual_score: float, group_score: float, member_factor: float = 1.0, bonus_override: Optional[float] = None) -> Dict[str, float]:
        return self.compute_final_multi_score(
            individual_score=individual_score,
            group_score=group_score,
            onsite_score=0.0,
            member_factor=member_factor,
            bonus_override=bonus_override,
        )

    def to_frontend_dict(self) -> Dict[str, Any]:
        """导出给 Web 前端的精简配置字典"""
        return {
            "id": self.id,
            "name": self.name,
            "scoring_architecture": self.scoring_architecture,
            "course_type": self.course_type,
            "supports_video": self.supports_video,
            "supports_fbx_inspect": self.supports_fbx_inspect,
            "has_onsite_track": self.has_onsite_track,
            "formula": {
                "onsite_weight": self.onsite_weight,
                "individual_weight": self.individual_weight,
                "bonus_weight": self.bonus_weight,
                "cap_total_score": self.cap_total_score,
                "default_member_factor": self.default_member_factor,
            },
            "individual": {
                "dimensions": self.get_dimensions("individual"),
                "image_slots": self.get_image_slots("individual"),
            },
            "group": {
                "dimensions": self.get_dimensions("group"),
                "image_slots": self.get_image_slots("group"),
            },
            "onsite": {
                "dimensions": self.get_dimensions("onsite"),
                "image_slots": self.get_image_slots("onsite"),
            },
        }


def load_rubric(project_root: Path, profile_name: str) -> RubricConfig:
    """从 config/rubrics/<profile_name>.yaml 加载配置"""
    rubric_path = project_root / "config" / "rubrics" / f"{profile_name}.yaml"
    if not rubric_path.exists():
        raise FileNotFoundError(f"找不到 Rubric 配置文件: {rubric_path}")
    with open(rubric_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return RubricConfig(data)
