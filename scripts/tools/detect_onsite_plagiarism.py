# -*- coding: utf-8 -*-
"""
现场考察同班几何雷同预警模块（零额外渲染开销）
基于已入库的 FBX 客观几何指标（面数、顶点数、网格对象数、拓扑比例、归一化包围盒长宽比）
在同班内执行成对相似度检测，识别疑似直接拷贝或轻度改动的雷同提交，供教师人工重点复核。
"""

import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))


def _norm_aspect(dims: List[float]) -> Tuple[float, float, float]:
    """将三维包围盒尺寸排序并归一化为长宽比（消除 90°/180° 旋转与统一缩放差异）"""
    if not dims or len(dims) != 3:
        return (0.0, 0.0, 0.0)
    vals = sorted(abs(float(x)) for x in dims)
    m = vals[-1]
    if m <= 1e-6:
        return (0.0, 0.0, 0.0)
    return (vals[0] / m, vals[1] / m, 1.0)


def _rel_diff(a: float, b: float) -> float:
    denom = max(abs(a), abs(b), 1.0)
    return abs(a - b) / denom


def _aspect_diff(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def detect_onsite_similarity_pairs(
    works: List[Dict[str, Any]],
    min_polys: int = 150,
) -> List[Dict[str, Any]]:
    """
    在同班现场考察作品中检测疑似雷同作品对。
    返回列表每项:
    {
        "class_name": "1班",
        "level": "high" | "medium",
        "work_a": {...},
        "work_b": {...},
        "poly_diff_pct": 0.0,
        "vert_diff_pct": 0.0,
        "aspect_diff": 0.0,
        "reason": "..."
    }
    """
    by_class: Dict[str, List[Dict[str, Any]]] = {}
    for w in works:
        if w.get("track") != "onsite":
            continue
        m = w.get("fbx_metrics") or {}
        if m.get("status") != "ok":
            continue
        if int(m.get("poly_count", 0) or 0) < min_polys:
            continue
        cls_name = (w.get("class_name") or (w.get("onsite_meta") or {}).get("class_name") or "").strip()
        by_class.setdefault(cls_name, []).append(w)

    pairs: List[Dict[str, Any]] = []
    for cls_name, cls_works in sorted(by_class.items()):
        feats = []
        for w in cls_works:
            m = w.get("fbx_metrics") or {}
            feats.append({
                "work": w,
                "polys": int(m.get("poly_count", 0) or 0),
                "verts": int(m.get("vertex_count", 0) or 0),
                "meshes": int(m.get("mesh_count", 0) or 0),
                "quad": float(m.get("quad_ratio", 0.0) or 0.0),
                "tri": float(m.get("tri_ratio", 0.0) or 0.0),
                "aspect": _norm_aspect(m.get("dimensions_m") or []),
            })

        n = len(feats)
        for i in range(n):
            fa = feats[i]
            for j in range(i + 1, n):
                fb = feats[j]
                p_diff = _rel_diff(fa["polys"], fb["polys"])
                if p_diff > 0.025:
                    continue
                v_diff = _rel_diff(fa["verts"], fb["verts"])
                if v_diff > 0.025:
                    continue
                a_diff = _aspect_diff(fa["aspect"], fb["aspect"])
                if a_diff > 0.03:
                    continue
                q_diff = abs(fa["quad"] - fb["quad"])
                t_diff = abs(fa["tri"] - fb["tri"])
                mesh_diff = abs(fa["meshes"] - fb["meshes"])

                level = None
                if p_diff <= 0.005 and v_diff <= 0.005 and mesh_diff <= 1 and a_diff <= 0.015 and q_diff <= 0.5:
                    level = "high"
                elif p_diff <= 0.02 and v_diff <= 0.02 and mesh_diff <= 2 and a_diff <= 0.025 and q_diff <= 1.2 and t_diff <= 1.2:
                    level = "medium"

                if level:
                    wa, wb = fa["work"], fb["work"]
                    reason = (
                        f"面数({fa['polys']} vs {fb['polys']}, 差{p_diff*100:.2f}%), "
                        f"顶点({fa['verts']} vs {fb['verts']}, 差{v_diff*100:.2f}%), "
                        f"对象数({fa['meshes']} vs {fb['meshes']}), "
                        f"比例差({a_diff:.3f})"
                    )
                    pairs.append({
                        "class_name": cls_name,
                        "level": level,
                        "work_a": {
                            "work_id": wa["work_id"],
                            "student_id": wa.get("student_id", ""),
                            "student_name": wa.get("student_name", ""),
                            "folder_name": wa.get("folder_name", ""),
                        },
                        "work_b": {
                            "work_id": wb["work_id"],
                            "student_id": wb.get("student_id", ""),
                            "student_name": wb.get("student_name", ""),
                            "folder_name": wb.get("folder_name", ""),
                        },
                        "poly_diff_pct": round(p_diff * 100, 2),
                        "vert_diff_pct": round(v_diff * 100, 2),
                        "aspect_diff": round(a_diff, 4),
                        "reason": reason,
                    })

    pairs.sort(key=lambda x: (0 if x["level"] == "high" else 1, x["poly_diff_pct"], x["vert_diff_pct"]))
    return pairs


def detect_onsite_similarity_map(works: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """返回 {work_id: [{"peer_work_id", "peer_name", "peer_student_id", "level", "reason"}, ...]} 映射"""
    pairs = detect_onsite_similarity_pairs(works)
    sim_map: Dict[str, List[Dict[str, Any]]] = {}
    for p in pairs:
        wa, wb = p["work_a"], p["work_b"]
        sim_map.setdefault(wa["work_id"], []).append({
            "peer_work_id": wb["work_id"],
            "peer_name": wb["student_name"] or wb["folder_name"],
            "peer_student_id": wb["student_id"],
            "level": p["level"],
            "reason": p["reason"],
        })
        sim_map.setdefault(wb["work_id"], []).append({
            "peer_work_id": wa["work_id"],
            "peer_name": wa["student_name"] or wa["folder_name"],
            "peer_student_id": wa["student_id"],
            "level": p["level"],
            "reason": p["reason"],
        })
    return sim_map


if __name__ == "__main__":
    from core.storage import get_storage
    works = get_storage().list_works(track="onsite")
    pairs = detect_onsite_similarity_pairs(works)
    print(f"扫描现场考察作品: {len(works)} 份 | 检出疑似几何雷同对: {len(pairs)} 对")
    for idx, p in enumerate(pairs, 1):
        print(
            f"  [{idx}] [{p['level'].upper()}] {p['class_name']} | "
            f"{p['work_a']['student_id']} {p['work_a']['student_name']} <-> "
            f"{p['work_b']['student_id']} {p['work_b']['student_name']} | {p['reason']}"
        )
