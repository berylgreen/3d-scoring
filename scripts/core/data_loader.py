# -*- coding: utf-8 -*-
"""
统一数据加载、目录扫描、命名解析与媒体/文档提取模块
适配双轨制（个人作品/ + 小组作品/）与 Rubric 动态图槽位配置。
"""

import base64
import hashlib
import os
import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from docx import Document
import yaml

from core.config import settings
from core.logger import logger
from core.storage import get_storage

VIDEO_EXTENSIONS = settings.VIDEO_EXTENSIONS
IMAGE_EXTENSIONS = [".jpg", ".jpeg", ".png", ".bmp", ".webp"]
PROJECT_3D_EXTENSIONS = [".max", ".blend", ".ma", ".mb", ".c4d"]
SOURCE_3D_EXTENSIONS = PROJECT_3D_EXTENSIONS + [".fbx"]

IGNORE_DIRS = {
    "__pycache__", ".git", ".vscode", "node_modules", "Library", "Logs",
    "Temp", "obj", "Packages", "build", "UserSettings", "ProjectSettings",
    "result", "thumbnail_cache", "duplicates",
}


def _fast_rglob(folder_path: str, extensions: List[str]) -> List[Path]:
    """快速递归检索指定后缀文件，剪枝巨型无关目录"""
    results: List[Path] = []
    if not folder_path or not os.path.exists(folder_path):
        return results
    ext_set = {ext.lower() for ext in extensions}
    for root, dirs, files in os.walk(folder_path):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        root_path = Path(root)
        for f in files:
            if f.startswith("~$"):
                continue
            if Path(f).suffix.lower() in ext_set:
                results.append(root_path / f)
    results.sort(key=lambda p: p.name.lower())
    return results


# ==============================================================================
# 文件夹命名解析（适配 2026 新规 & 兼容旧规）
# ==============================================================================
def parse_individual_folder_name(folder_name: str) -> Dict[str, str]:
    """
    解析个人作品文件夹名：
    - 新规: 个人作品名称_学号_姓名  (例如: 镇国宝塔_202601001_张三)
    - 旧规: 学号_姓名_作品名称      (例如: 124232023001_张三_保护环境)
    """
    clean = folder_name.strip()

    # 新规匹配：作品名_学号(6~16位数字)_姓名
    m_new = re.match(r'^(.+?)[_\-\s—]+(\d{6,16})[_\-\s—]+([\u4e00-\u9fa5A-Za-z·]+)$', clean)
    if m_new:
        return {
            "project_name": m_new.group(1).strip(),
            "student_id": m_new.group(2).strip(),
            "student_name": m_new.group(3).strip(),
        }

    # 旧规匹配：学号_姓名(_作品名)
    m_old = re.match(r'^(\d{6,16})[_\-\s—]+([\u4e00-\u9fa5A-Za-z·]+)(?:[_\-\s—]+(.*))?$', clean)
    if m_old:
        return {
            "project_name": (m_old.group(3) or clean).strip(),
            "student_id": m_old.group(1).strip(),
            "student_name": m_old.group(2).strip(),
        }

    # 兜底：任意位置提取 8~16 位数字作学号
    sid_m = re.search(r'(\d{8,16})', clean)
    sid = sid_m.group(1) if sid_m else ""
    parts = [p for p in re.split(r'[_\-\s—]+', clean) if p and p != sid]
    sname = parts[-1] if parts and re.match(r'^[\u4e00-\u9fa5]{2,4}$', parts[-1]) else clean
    proj = parts[0] if len(parts) >= 2 else clean
    return {
        "project_name": proj,
        "student_id": sid,
        "student_name": sname,
    }


def parse_group_folder_name(folder_name: str) -> Dict[str, object]:
    """
    解析小组整合作品文件夹名：
    - 新规: 小组作品名称_组长姓名_组员姓名1_组员姓名2_组员姓名3
    """
    clean = folder_name.strip()
    parts = [p.strip() for p in re.split(r'[_\-—]+', clean) if p.strip()]
    if len(parts) >= 2:
        project_name = parts[0]
        members = []
        for idx, token in enumerate(parts[1:]):
            # 去掉可能带的“组长”“组员”前缀
            name = re.sub(r'^(组长|组员)[:：\s]*', '', token).strip()
            if name and len(name) <= 8:
                members.append({
                    "student_id": "",
                    "student_name": name,
                    "role_description": "组长" if idx == 0 else "组员",
                })
        return {"project_name": project_name, "members": members}

    return {"project_name": clean, "members": []}


# ==============================================================================
# 磁盘扫描与数据库同步
# ==============================================================================
def collect_works_from_disk(track: str) -> List[Dict]:
    """扫描指定轨道目录（individual -> 个人作品/, group -> 小组作品/）"""
    if track == "individual":
        root_dir = settings.INDIVIDUAL_WORKS_DIR
    elif track == "group":
        root_dir = settings.GROUP_WORKS_DIR
    else:
        root_dir = settings.WORKS_ROOT_DIR

    targets: List[Dict] = []
    if not root_dir.exists() or not root_dir.is_dir():
        logger.info(f"目录不存在，跳过扫描 ({track}): {root_dir}")
        return targets

    for entry in sorted(root_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        folder_name = entry.name.strip()
        if folder_name in IGNORE_DIRS or folder_name.startswith("."):
            continue

        # 自动穿透单层同名嵌套目录（如 解压出 A/A/01_源文件）
        actual_path = entry
        nested = entry / folder_name
        if nested.exists() and nested.is_dir():
            actual_path = nested

        item: Dict = {
            "track": track,
            "folder_name": folder_name,
            "folder_path": str(actual_path),
        }
        if track == "individual":
            parsed = parse_individual_folder_name(folder_name)
            item.update(parsed)
        else:
            parsed = parse_group_folder_name(folder_name)
            item["project_name"] = parsed["project_name"]
            item["members"] = parsed["members"]

        targets.append(item)
    return targets


# ==============================================================================
# 现场考察 zip 归组、编码兼容解压与目录扫描
# ==============================================================================
def parse_onsite_zip_name(filename: str, default_stage: str = "unknown") -> Optional[Dict[str, str]]:
    """
    解析现场考察 zip 命名（全面兼容真实学生变体）：
    - 124722026094_张淇_终稿.zip
    - 124722026095张钰.zip
    - 124722026096第一次汪志堂.zip
    - 124722026098林荣超第一次.zip
    - 124722026118 黄依婷 最终版.zip
    """
    stem = Path(filename).stem.strip()
    m_sid = re.match(r'^(\d{8,16})(.*)$', stem)
    if not m_sid:
        return None
    sid = m_sid.group(1).strip()
    rest = m_sid.group(2).strip()

    if re.search(r'(初稿|第一次|第1次|一稿|draft)', rest, re.IGNORECASE):
        stage = "draft"
    elif re.search(r'(终稿|最终|第二次|第2次|二稿|final)', rest, re.IGNORECASE):
        stage = "final"
    else:
        stage = default_stage

    # 剥离阶段关键词后再提取学生姓名，兼容“124722026096第一次汪志堂.zip”
    cleaned = re.sub(
        r'(初稿|终稿|最终版|最终|第一次|第1次|第二次|第2次|一稿|二稿|draft|final)',
        ' ',
        rest,
        flags=re.IGNORECASE,
    )
    m_name = re.search(r'([\u4e00-\u9fa5·]{2,4})', cleaned)
    sname = m_name.group(1).strip() if m_name else sid

    return {"student_id": sid, "student_name": sname, "stage": stage}


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> List[str]:
    """安全解压 zip（兼容 Windows GBK/UTF-8 编码，跳过已解压文件）"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: List[str] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                raw_name = info.filename
                # 修复非 UTF-8 标记的 Windows 中文压缩包乱码
                if not (info.flag_bits & 0x800):
                    try:
                        raw_name = raw_name.encode("cp437").decode("gbk")
                    except Exception:
                        pass
                base = os.path.basename(raw_name.replace("\\", "/"))
                if not base or base.startswith("~$") or base.startswith("."):
                    continue
                target_file = dest_dir / base
                if not target_file.exists() or target_file.stat().st_size != info.file_size:
                    with zf.open(info, "r") as src, open(target_file, "wb") as dst:
                        dst.write(src.read())
                extracted.append(str(target_file))
    except Exception as e:
        logger.warning(f"解压现场考察包失败 {zip_path}: {e}")
    return extracted


def resolve_onsite_reference_image(ref_img: str) -> str:
    """解析现场考察参考图路径：相对路径相对于 data_dir/现场考察/ 解析，绝对路径原样保留"""
    if not ref_img:
        return ""
    p = Path(ref_img)
    if p.is_absolute():
        return os.path.normpath(str(p))
    return os.path.normpath(str(settings.ONSITE_WORKS_DIR / p))


def get_onsite_exams_yaml_path() -> Path:
    """返回数据侧分班考题缓存文件路径：<data_dir>/现场考察/exams.yaml"""
    return settings.ONSITE_WORKS_DIR / "exams.yaml"


def _compute_file_sha256(file_path: str) -> str:
    """计算文件 SHA256，用于检测分班参考图是否发生替换"""
    if not file_path or not os.path.exists(file_path):
        return ""
    h = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def load_onsite_exams_yaml() -> Dict[str, Dict[str, Any]]:
    """读取 <data_dir>/现场考察/exams.yaml（不存在或格式异常时返回空字典）"""
    yaml_path = get_onsite_exams_yaml_path()
    if not yaml_path.exists():
        return {}
    try:
        with open(yaml_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        if not isinstance(raw, dict):
            return {}
        # 兼容顶层直接写 {"1班": {...}} 或包裹在 {"class_exams": {...}} 中
        data = raw.get("class_exams") if isinstance(raw.get("class_exams"), dict) else raw
        return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    except Exception as e:
        logger.warning(f"读取现场考察考题配置失败 ({yaml_path}): {e}")
        return {}


def save_onsite_exam_entry(class_name: str, entry: Dict[str, Any]) -> Path:
    """将单班考题配置（含大模型预提取清单）原子写回 <data_dir>/现场考察/exams.yaml"""
    yaml_path = get_onsite_exams_yaml_path()
    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_onsite_exams_yaml()

    # 若参考图位于现场考察目录下，存为相对路径以保持数据目录可迁移
    ref_raw = str(entry.get("reference_image") or "")
    ref_to_save = ref_raw
    if ref_raw:
        try:
            rel = os.path.relpath(ref_raw, str(settings.ONSITE_WORKS_DIR))
            if not rel.startswith("..") and not os.path.isabs(rel):
                ref_to_save = rel.replace("\\", "/")
        except ValueError:
            pass

    saved_entry = dict(entry)
    saved_entry["reference_image"] = ref_to_save
    existing[class_name] = saved_entry

    header = (
        "# 现场考察分班考题与核查清单（系统可基于各班参考图自动生成并缓存）\n"
        "# 教师可直接微调 title / checklist；若手动修改后不希望换图前被覆盖，请保持 auto_generated: false\n"
    )
    body = yaml.safe_dump(
        {"class_exams": existing},
        allow_unicode=True,
        sort_keys=False,
        width=120,
    )
    tmp_path = yaml_path.with_name(yaml_path.name + ".tmp")
    tmp_path.write_text(header + body, encoding="utf-8")
    tmp_path.replace(yaml_path)
    return yaml_path


def _extract_title_from_ref_filename(filename: str, class_name: str) -> str:
    """从参考图文件名剥离班级前缀提取考题标题，如 '1班_B2_风车磨坊.jpg' -> 'B2_风车磨坊'"""
    stem = Path(filename).stem.strip()
    if class_name:
        cleaned = re.sub(rf'(?<!\d){re.escape(class_name)}', '', stem, count=1).strip(" _-—·()（）[]【】")
        if cleaned and cleaned not in ("参考图", "考题参考图", "原图", "ref", "reference"):
            return cleaned
    return f"{class_name}现场考察" if class_name else stem


def _discover_class_reference_image(class_name: str) -> Tuple[str, str]:
    """
    在 <data_dir>/现场考察/ 根目录按班级名自动发现参考图：
    - 优先匹配以 '<class_name>' 开头（且后续非数字，防 1班 误匹配 11班）的图片
    - 其次匹配文件名中包含独立 '<class_name>' 的图片
    返回: (绝对路径, 自动推导的考题标题)
    """
    root_dir = settings.ONSITE_WORKS_DIR
    if not class_name or not root_dir.exists() or not root_dir.is_dir():
        return "", ""

    ext_set = {e.lower() for e in IMAGE_EXTENSIONS}
    root_images = sorted(
        [p for p in root_dir.iterdir() if p.is_file() and p.suffix.lower() in ext_set and not p.name.startswith("~$")],
        key=lambda p: p.name.lower(),
    )
    if not root_images:
        return "", ""

    prefix_pat = re.compile(rf'^{re.escape(class_name)}(?!\d)')
    token_pat = re.compile(rf'(?<!\d){re.escape(class_name)}(?!\d)')

    for pat in (prefix_pat, token_pat):
        for img in root_images:
            if pat.search(img.stem):
                return os.path.normpath(str(img)), _extract_title_from_ref_filename(img.name, class_name)
    return "", ""


def normalize_weighted_items(
    raw_items: Any,
    target_total: int,
    id_prefix: str = "I",
) -> List[Dict[str, Any]]:
    """
    将构件级加权核查项列表规范化，确保整数满分之和严格等于 target_total（如 35 分）。
    """
    if not isinstance(raw_items, list):
        return []
    parsed: List[Dict[str, Any]] = []
    for idx, it in enumerate(raw_items, 1):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        criteria = str(it.get("criteria") or "").strip()
        item_id = str(it.get("id") or f"{id_prefix}{idx}").strip()
        try:
            weight = float(it.get("max_score", 0))
        except (TypeError, ValueError):
            weight = 0.0
        if weight <= 0:
            weight = 1.0
        parsed.append({
            "id": item_id,
            "name": name,
            "raw_weight": weight,
            "criteria": criteria,
        })
    if not parsed:
        return []

    total_w = sum(p["raw_weight"] for p in parsed)
    exact = [p["raw_weight"] / total_w * target_total for p in parsed]
    floors = [max(1, int(val)) for val in exact]
    # 保证总和精确等于 target_total（最大余数法调整）
    diff = target_total - sum(floors)
    if diff > 0:
        order = sorted(range(len(parsed)), key=lambda i: exact[i] - floors[i], reverse=True)
        for k in range(diff):
            floors[order[k % len(order)]] += 1
    elif diff < 0:
        order = sorted(range(len(parsed)), key=lambda i: (floors[i], exact[i] - floors[i]), reverse=True)
        rem = -diff
        for i in order:
            if rem <= 0:
                break
            can_sub = floors[i] - 1
            if can_sub > 0:
                take = min(can_sub, rem)
                floors[i] -= take
                rem -= take

    return [
        {
            "id": parsed[i]["id"],
            "name": parsed[i]["name"],
            "max_score": floors[i],
            "criteria": parsed[i]["criteria"],
        }
        for i in range(len(parsed))
    ]


def format_weighted_rubric_for_prompt(exam_cfg: Dict[str, Any]) -> str:
    """将分班构件级加权得分表格式化为 Prompt 区块（无加权项时返回空字符串）"""
    s_items = exam_cfg.get("structure_items") or []
    d_items = exam_cfg.get("detail_items") or []
    if not s_items and not d_items:
        return ""

    lines = ["【本班构件级加权得分表（⚠️ 必须按以下子项逐项给分，系统将自动聚合求和，严禁超项满分）】"]
    if s_items:
        s_sum = sum(int(i.get("max_score", 0)) for i in s_items)
        lines.append(f"A. 结构比例子项（合计 {s_sum} 分 -> 对应 structure_proportion）:")
        for it in s_items:
            crit = f" — 核查要点: {it['criteria']}" if it.get("criteria") else ""
            lines.append(f"  - [{it['id']}] {it['name']} (0~{it['max_score']}分){crit}")
    if d_items:
        d_sum = sum(int(i.get("max_score", 0)) for i in d_items)
        lines.append(f"B. 细节与完整度子项（合计 {d_sum} 分 -> 对应 details_props）:")
        for it in d_items:
            crit = f" — 核查要点: {it['criteria']}" if it.get("criteria") else ""
            lines.append(f"  - [{it['id']}] {it['name']} (0~{it['max_score']}分){crit}")
    return "\n".join(lines)


def resolve_onsite_class_exam(class_name: str) -> Dict[str, Any]:
    """
    统一解析指定班级的现场考察考题配置（支持每班独立参考图与自动清单缓存）：
    优先级:
      1. 数据目录 <data_dir>/现场考察/exams.yaml
      2. 自动扫描 <data_dir>/现场考察/ 根目录按班级名命名的参考图（如 1班_xxx.jpg）
      3. Rubric YAML 中的 onsite.class_exams 静态兜底
    绝不跨班错配到其他班级的参考图。
    """
    cls_name = (class_name or "").strip()
    exams_yaml = load_onsite_exams_yaml()
    yaml_entry = exams_yaml.get(cls_name) or {}
    rubric_entry = settings.RUBRIC.get_class_exam_config(cls_name) if cls_name else {}

    # 1. 确定当前有效参考图路径
    ref_img = ""
    auto_title = ""
    source = "none"

    yaml_ref = resolve_onsite_reference_image(str(yaml_entry.get("reference_image") or ""))
    if yaml_ref and os.path.exists(yaml_ref):
        ref_img = yaml_ref
        source = "exams_yaml"

    if not ref_img:
        disc_ref, disc_title = _discover_class_reference_image(cls_name)
        if disc_ref and os.path.exists(disc_ref):
            ref_img = disc_ref
            auto_title = disc_title
            source = "auto_discovered"

    if not ref_img:
        rubric_ref = resolve_onsite_reference_image(str(rubric_entry.get("reference_image") or ""))
        if rubric_ref and os.path.exists(rubric_ref):
            ref_img = rubric_ref
            source = "rubric_fallback"

    # 2. 校验参考图指纹是否变化（若换了新图，则原自动生成的清单需要刷新）
    current_sha = _compute_file_sha256(ref_img) if ref_img else ""
    cached_sha = str(yaml_entry.get("image_sha256") or "")
    image_changed = bool(ref_img and cached_sha and current_sha and cached_sha != current_sha)

    # 3. 确定 title、checklist 与构件级加权得分表
    checklist = ""
    if not image_changed and yaml_entry.get("checklist"):
        checklist = str(yaml_entry.get("checklist") or "").strip()
    elif not image_changed and rubric_entry.get("checklist"):
        checklist = str(rubric_entry.get("checklist") or "").strip()

    s_max = next((int(d.get("max", 35)) for d in settings.RUBRIC.get_dimensions("onsite") if d.get("key") == "structure_proportion"), 35)
    d_max = next((int(d.get("max", 35)) for d in settings.RUBRIC.get_dimensions("onsite") if d.get("key") == "details_props"), 35)
    structure_items = normalize_weighted_items(yaml_entry.get("structure_items"), s_max, "S") if not image_changed else []
    detail_items = normalize_weighted_items(yaml_entry.get("detail_items"), d_max, "D") if not image_changed else []

    title = (
        (str(yaml_entry.get("title") or "").strip() if not image_changed else "")
        or auto_title
        or (_extract_title_from_ref_filename(os.path.basename(ref_img), cls_name) if ref_img else "")
        or str(rubric_entry.get("title") or "").strip()
        or (f"{cls_name}现场考察" if cls_name else "现场考察")
    )

    needs_checklist_gen = bool(ref_img and (not checklist or image_changed))

    return {
        "class_name": cls_name,
        "title": title,
        "reference_image": ref_img,
        "checklist": checklist,
        "structure_items": structure_items,
        "detail_items": detail_items,
        "image_sha256": current_sha,
        "needs_checklist_gen": needs_checklist_gen,
        "source": source,
    }


def collect_onsite_works_from_disk() -> List[Dict]:
    """
    扫描 data_dir/现场考察/ 下的分班目录（优先 1班_output / 2班_output，其次 1班 / 2班），
    按学号自动归组初稿与终稿 zip，并安全解压到 result/onsite_cache/<班级_学号_姓名>/。
    """
    root_dir = settings.ONSITE_WORKS_DIR
    if not root_dir.exists() or not root_dir.is_dir():
        return []

    # 识别班级子目录：支持同班存在多个 _output 目录（如 2班_初稿_output + 2班_终稿_output）合并扫描
    raw_class_dirs: Dict[str, List[Path]] = {}
    for entry in sorted(root_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.name in IGNORE_DIRS:
            continue
        m_cls = re.search(r'(\d{1,2}班)', entry.name)
        if not m_cls:
            continue
        cls_name = m_cls.group(1)
        raw_class_dirs.setdefault(cls_name, []).append(entry)

    class_dirs: Dict[str, List[Path]] = {}
    for cls_name, dirs in raw_class_dirs.items():
        output_dirs = [d for d in dirs if "output" in d.name.lower()]
        class_dirs[cls_name] = output_dirs if output_dirs else dirs

    results: List[Dict] = []
    for cls_name, dir_list in sorted(class_dirs.items()):
        exam_cfg = resolve_onsite_class_exam(cls_name)
        exam_title = exam_cfg.get("title", f"{cls_name}现场考察")
        ref_img = exam_cfg.get("reference_image", "")

        # 按学号合并归组同班全部目录下的 zip（自动结合目录名推断初稿/终稿阶段）
        grouped: Dict[str, Dict] = {}
        for cls_dir in dir_list:
            dir_name = cls_dir.name
            if re.search(r'(初稿|第一次|第1次|draft)', dir_name, re.IGNORECASE):
                dir_default_stage = "draft"
            elif re.search(r'(终稿|最终|第二次|第2次|final)', dir_name, re.IGNORECASE):
                dir_default_stage = "final"
            else:
                dir_default_stage = "unknown"

            for zp in sorted(cls_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime):
                parsed = parse_onsite_zip_name(zp.name, default_stage=dir_default_stage)
                if not parsed:
                    continue
                sid = parsed["student_id"]
                rec = grouped.setdefault(sid, {
                    "student_id": sid,
                    "student_name": parsed["student_name"],
                    "draft_zips": [],
                    "final_zips": [],
                    "unknown_zips": [],
                })
                # 优先保留不含数字/更规整的中文姓名
                if rec["student_name"] == sid and parsed["student_name"] != sid:
                    rec["student_name"] = parsed["student_name"]

                # 若目录明确标记为初稿/终稿，以目录阶段为准（避免学生初稿包误命名或终稿包未标阶段）
                stage = dir_default_stage if dir_default_stage != "unknown" else parsed["stage"]
                if stage == "draft":
                    rec["draft_zips"].append(zp)
                elif stage == "final":
                    rec["final_zips"].append(zp)
                else:
                    rec["unknown_zips"].append(zp)

        for sid, rec in sorted(grouped.items()):
            sname = rec["student_name"]
            draft_zip = rec["draft_zips"][-1] if rec["draft_zips"] else None
            final_zip = rec["final_zips"][-1] if rec["final_zips"] else None

            # 处理未标注阶段或仅提交一次的边界情况
            if not final_zip and rec["unknown_zips"]:
                final_zip = rec["unknown_zips"][-1]
                if not draft_zip and len(rec["unknown_zips"]) >= 2:
                    draft_zip = rec["unknown_zips"][0]
            missing_final = False
            if not final_zip and draft_zip:
                final_zip = draft_zip
                missing_final = True

            folder_name = f"{cls_name}_{sid}_{sname}"
            cache_dir = settings.ONSITE_CACHE_DIR / folder_name
            draft_dir = cache_dir / "draft"
            final_dir = cache_dir / "final"
            renders_dir = cache_dir / "renders"
            renders_dir.mkdir(parents=True, exist_ok=True)

            draft_fbx = ""
            final_fbx = ""
            has_draft_max = False
            has_final_max = False

            if draft_zip and not missing_final:
                files = _safe_extract_zip(draft_zip, draft_dir)
                draft_fbx = next((f for f in files if f.lower().endswith(".fbx")), "")
                has_draft_max = any(f.lower().endswith((".max", ".blend")) for f in files)
            if final_zip:
                files = _safe_extract_zip(final_zip, final_dir)
                final_fbx = next((f for f in files if f.lower().endswith(".fbx")), "")
                has_final_max = any(f.lower().endswith((".max", ".blend")) for f in files)

            results.append({
                "track": "onsite",
                "folder_name": folder_name,
                "folder_path": str(cache_dir),
                "project_name": f"{exam_title} ({sname})",
                "class_name": cls_name,
                "student_id": sid,
                "student_name": sname,
                "onsite_meta": {
                    "class_name": cls_name,
                    "exam_title": exam_title,
                    "reference_image": ref_img,
                    "draft_zip": str(draft_zip) if draft_zip and not missing_final else "",
                    "final_zip": str(final_zip) if final_zip else "",
                    "draft_fbx": draft_fbx,
                    "final_fbx": final_fbx,
                    "has_draft": bool(draft_zip and not missing_final),
                    "has_final": bool(final_zip and not missing_final),
                    "has_draft_max": has_draft_max,
                    "has_final_max": has_final_max,
                    "renders_dir": str(renders_dir),
                },
            })
    return results


def sync_disk_to_db(tracks: Optional[List[str]] = None) -> int:
    """将磁盘上的个人/小组/现场考察作品同步入 SQLite 数据库，返回发现总数"""
    storage = get_storage()
    if tracks is None:
        target_tracks = ["individual", "group"]
        if settings.RUBRIC.has_onsite_track:
            target_tracks.append("onsite")
    else:
        target_tracks = tracks

    count = 0
    for track in target_tracks:
        items = collect_onsite_works_from_disk() if track == "onsite" else collect_works_from_disk(track)
        for item in items:
            blend_files = _fast_rglob(item["folder_path"], [".blend"])
            storage.upsert_discovered_work(
                track=track,
                folder_name=item["folder_name"],
                folder_path=item["folder_path"],
                project_name=item.get("project_name", item["folder_name"]),
                class_name=item.get("class_name", ""),
                student_id=item.get("student_id", ""),
                student_name=item.get("student_name", ""),
                is_blender=bool(blend_files),
                default_members=item.get("members"),
                onsite_meta=item.get("onsite_meta"),
            )
            count += 1
    return count


# ==============================================================================
# 媒体与源文件定位
# ==============================================================================
def find_fbx_files(folder_path: str) -> List[str]:
    """查找作品目录下的 .fbx 文件（优先 *_opensubdiv.fbx 与 01_源文件 目录）"""
    if not folder_path or not os.path.exists(folder_path):
        return []
    all_fbx = _fast_rglob(folder_path, [".fbx"])
    # 优先选用 3ds Max 无损转换后的 *_opensubdiv.fbx，其次 01_源文件 目录，再按体积降序
    all_fbx.sort(
        key=lambda p: (
            0 if p.name.lower().endswith("_opensubdiv.fbx") else 1,
            0 if "源文件" in str(p.parent) else 1,
            -p.stat().st_size,
        )
    )
    return [str(p) for p in all_fbx]


def _get_zip_member_basenames(zip_path: str) -> Optional[set]:
    """读取当前有效 zip 包内的文件名集合，用于过滤缓存目录中被覆盖的历史残留文件"""
    if not zip_path or not os.path.exists(zip_path):
        return None
    try:
        names = set()
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                raw_name = info.filename
                if not (info.flag_bits & 0x800):
                    try:
                        raw_name = raw_name.encode("cp437").decode("gbk")
                    except Exception:
                        pass
                base = os.path.basename(raw_name.replace("\\", "/"))
                if base:
                    names.add(base.lower())
        return names
    except Exception:
        return None


def _is_backup_source_file(p: Path) -> bool:
    """判断是否为自动备份或恢复类历史文件"""
    lower_name = p.name.lower()
    lower_parent = p.parent.name.lower()
    backup_tokens = ("autoback", "backup", "recover", "_bak", ".bak")
    return any(tok in lower_name or tok in lower_parent for tok in backup_tokens)


def _pick_primary_project_file(stage_dir: Path, zip_path: str = "") -> Optional[Path]:
    """从单阶段目录（final / draft）中选取当前唯一有效的工程源文件，排除被覆盖的历史版本"""
    if not stage_dir.exists() or not stage_dir.is_dir():
        return None
    candidates = _fast_rglob(str(stage_dir), PROJECT_3D_EXTENSIONS)
    if not candidates:
        return None

    # 优先严格匹配当前有效 zip 内的成员，剔除历史覆盖解压残留
    valid_names = _get_zip_member_basenames(zip_path)
    if valid_names is not None:
        matched = [p for p in candidates if p.name.lower() in valid_names]
        if matched:
            candidates = matched

    # 剔除自动备份文件
    non_backup = [p for p in candidates if not _is_backup_source_file(p)]
    if non_backup:
        candidates = non_backup

    # 若仍存在多个候选，按修改时间最新、文件体积最大选取主工程文件
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.stat().st_size), reverse=True)
    return candidates[0]


def _format_source_file_entry(f: Path, stage: str = "", stage_label: str = "") -> Dict[str, str]:
    size_mb = f.stat().st_size / (1024 * 1024)
    entry = {
        "name": f.name,
        "path": str(f),
        "size": f"{size_mb:.1f} MB",
        "ext": f.suffix.lower(),
    }
    if stage:
        entry["stage"] = stage
    if stage_label:
        entry["stage_label"] = stage_label
    return entry


def find_source_3d_files(
    folder_path: str,
    track: str = "individual",
    onsite_meta: Optional[Dict] = None,
) -> List[Dict[str, str]]:
    """
    查找工程源文件列表（.max/.blend/.ma/.mb/.c4d，不含 .fbx）：
    - onsite 轨道：仅返回当前有效的终版与初版工程源文件（最多各 1 个），自动过滤被覆盖的历史版本；
    - 个人/小组轨道：返回工程源文件，过滤自动备份类历史文件。
    """
    if not folder_path or not os.path.exists(folder_path):
        return []

    if track == "onsite":
        root = Path(folder_path)
        om = onsite_meta or {}
        result: List[Dict[str, str]] = []

        final_file = _pick_primary_project_file(root / "final", om.get("final_zip", ""))
        if final_file:
            result.append(_format_source_file_entry(final_file, stage="final", stage_label="终版"))
        elif om.get("has_draft", True):
            draft_file = _pick_primary_project_file(root / "draft", om.get("draft_zip", ""))
            if draft_file:
                result.append(_format_source_file_entry(draft_file, stage="draft", stage_label="初版"))
        return result

    files = _fast_rglob(folder_path, PROJECT_3D_EXTENSIONS)
    non_backup = [p for p in files if not _is_backup_source_file(p)]
    if non_backup:
        files = non_backup
    files.sort(key=lambda x: x.stat().st_size, reverse=True)
    return [_format_source_file_entry(f) for f in files]


def find_primary_max_file(
    folder_path: str,
    track: str = "individual",
    onsite_meta: Optional[Dict] = None,
) -> str:
    """
    按轨道定位作品的主 .max 源文件（过滤自动备份文件）：
    - onsite 轨道：优先定位终稿 final/ 目录下的有效 .max 文件；
    - individual / group 轨道：优先 01_源文件 目录，其次按文件体积降序。
    """
    if track == "onsite":
        om = onsite_meta or {}
        final_fbx = om.get("final_fbx", "")
        renders_dir = om.get("renders_dir", "")
        if final_fbx:
            final_dir = Path(final_fbx).parent
        elif renders_dir:
            final_dir = Path(renders_dir).parent / "final"
        elif folder_path:
            final_dir = Path(folder_path) / "final"
        else:
            return ""

        if not final_dir.exists() or not final_dir.is_dir():
            return ""

        candidates = _fast_rglob(str(final_dir), [".max"])
        if not candidates:
            return ""
        valid_names = _get_zip_member_basenames(om.get("final_zip", ""))
        if valid_names is not None:
            matched = [p for p in candidates if p.name.lower() in valid_names]
            if matched:
                candidates = matched
        non_backup = [p for p in candidates if not _is_backup_source_file(p)]
        if non_backup:
            candidates = non_backup
        candidates.sort(key=lambda p: (p.stat().st_mtime, p.stat().st_size), reverse=True)
        return str(candidates[0])

    if not folder_path or not os.path.exists(folder_path):
        return ""
    candidates = _fast_rglob(folder_path, [".max"])
    if not candidates:
        return ""
    non_backup = [p for p in candidates if not _is_backup_source_file(p)]
    if non_backup:
        candidates = non_backup
    candidates.sort(key=lambda p: (0 if "源文件" in str(p.parent) else 1, -p.stat().st_size))
    return str(candidates[0])


def find_video_file(folder_path: str) -> Optional[str]:
    if not folder_path or not os.path.exists(folder_path):
        return None
    candidates = _fast_rglob(folder_path, VIDEO_EXTENSIONS)
    if not candidates:
        return None
    folder_name = os.path.basename(folder_path.rstrip(r'\/')).lower()

    def sort_key(p: Path):
        name = p.name.lower()
        score = 10000 if p.suffix.lower() == ".mp4" else 0
        if folder_name in name:
            score += 1000
        if "最终" in name:
            score += 100
        return (score, p.stat().st_size)

    candidates.sort(key=sort_key, reverse=True)
    return str(candidates[0])


def _find_effect_dir(folder_path: str) -> Tuple[Optional[str], Optional[str]]:
    """定位 03_作品效果图 目录与 从文档提取的图片 兜底目录"""
    target_dir = None
    extracted_dir = None
    for root, dirs, _ in os.walk(folder_path):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        for d in dirs:
            if "作品效果图" in d:
                target_dir = os.path.join(root, d)
            elif "从文档提取的图片" in d:
                extracted_dir = os.path.join(root, d)
    return target_dir, extracted_dir


def find_render_images(folder_path: str) -> List[str]:
    """返回作品效果图目录下的全部有序图片路径（严格按编号排序，修复无序误判主参考图 Bug）"""
    if not folder_path or not os.path.exists(folder_path):
        return []
    target_dir, extracted_dir = _find_effect_dir(folder_path)
    chosen = target_dir or extracted_dir
    if not chosen:
        return []
    imgs = _fast_rglob(chosen, IMAGE_EXTENSIONS)

    def _num_sort_key(p: Path):
        m = re.match(r'^(\d+)', p.name)
        return (0, int(m.group(1)), p.name.lower()) if m else (1, 9999, p.name.lower())

    imgs.sort(key=_num_sort_key)
    return [str(p) for p in imgs]


def find_effect_images(folder_path: str, track: str = "individual", onsite_meta: Optional[Dict] = None) -> List[Dict[str, str]]:
    """
    按 Rubric 槽位配置返回结构化效果图列表:
    [{"index": 0, "label": "0_主参考图", "path": "..."}, ...]
    - 个人作品：固定 8 槽 (0~7)
    - 小组整合作品：固定 4 槽 (0~3) + 动态追加 4+ 槽
    - 现场考察：0号考题参考图 + 1~5号 Blender 自动渲染的白模/线框/初稿对比图
    """
    slot_cfg = settings.RUBRIC.get_image_slots(track)
    fixed_count = int(slot_cfg.get("fixed_count", 8))
    dynamic_extra = bool(slot_cfg.get("dynamic_extra", False))
    base_labels = list(slot_cfg.get("labels", []))

    if track == "onsite":
        renders_dir = Path(onsite_meta.get("renders_dir", "")) if onsite_meta else Path(folder_path) / "renders"
        cls_name = (onsite_meta or {}).get("class_name", "")
        resolved = resolve_onsite_class_exam(cls_name) if cls_name else {}
        cfg_ref = resolved.get("reference_image", "")
        meta_ref = resolve_onsite_reference_image((onsite_meta or {}).get("reference_image", ""))
        ref_img = cfg_ref if (cfg_ref and os.path.exists(cfg_ref)) else meta_ref
        expected_files = [
            ref_img if ref_img and os.path.exists(ref_img) else "",
            str(renders_dir / "1_终稿主视角白模.png") if (renders_dir / "1_终稿主视角白模.png").exists() else "",
            str(renders_dir / "2_终稿背面视角白模.png") if (renders_dir / "2_终稿背面视角白模.png").exists() else "",
            str(renders_dir / "3_终稿侧视角白模.png") if (renders_dir / "3_终稿侧视角白模.png").exists() else "",
            str(renders_dir / "6_终稿另一侧视角白模.png") if (renders_dir / "6_终稿另一侧视角白模.png").exists() else "",
            str(renders_dir / "4_终稿主视角线框.png") if (renders_dir / "4_终稿主视角线框.png").exists() else "",
        ]
        return [
            {
                "index": i,
                "label": base_labels[i] if i < len(base_labels) else f"{i}_视图",
                "path": expected_files[i] if i < len(expected_files) else "",
            }
            for i in range(fixed_count)
        ]

    if not folder_path or not os.path.exists(folder_path):
        return [
            {"index": i, "label": base_labels[i] if i < len(base_labels) else f"{i}_效果图", "path": ""}
            for i in range(fixed_count)
        ]

    target_dir, extracted_dir = _find_effect_dir(folder_path)
    active_dir = target_dir or extracted_dir
    all_images = _fast_rglob(active_dir, IMAGE_EXTENSIONS) if active_dir else _fast_rglob(folder_path, IMAGE_EXTENSIONS)

    def _match_prefix(imgs: List[Path], idx: int, used: set) -> str:
        patterns = [f"{idx}_", f"{idx}-", f"{idx}."]
        for pref in patterns:
            for p in imgs:
                if str(p) not in used and p.name.startswith(pref):
                    return str(p)
        # 单数字前缀且第二位非数字（避免 10 匹配到 1）
        s_idx = str(idx)
        for p in imgs:
            if str(p) in used:
                continue
            if p.name.startswith(s_idx) and (len(p.name) == len(s_idx) or not p.name[len(s_idx)].isdigit()):
                return str(p)
        return ""

    used = set()
    slots: List[Dict[str, str]] = []

    # 1. 优先精准匹配固定槽位编号
    for i in range(fixed_count):
        label = base_labels[i] if i < len(base_labels) else f"{i}_效果图"
        matched = _match_prefix(all_images, i, used)
        if matched:
            used.add(matched)
        slots.append({"index": i, "label": label, "path": matched})

    # 2. 若存在于 03_作品效果图 且有未命名的剩余图，按顺序补齐空槽
    if active_dir:
        remaining = [str(p) for p in all_images if str(p) not in used]
        rem_iter = iter(remaining)
        for slot in slots:
            if not slot["path"]:
                nxt = next(rem_iter, "")
                if nxt:
                    slot["path"] = nxt
                    used.add(nxt)

        # 3. 小组模式开启 dynamic_extra 时，追加超出 fixed_count 的全景/特写图
        if dynamic_extra:
            extra_idx = fixed_count
            for p in all_images:
                sp = str(p)
                if sp not in used:
                    slots.append({
                        "index": extra_idx,
                        "label": f"{extra_idx}_全景特写{extra_idx - 1}",
                        "path": sp,
                    })
                    used.add(sp)
                    extra_idx += 1

    return slots


def find_thumbnail(folder_path: str, track: str = "individual") -> Optional[str]:
    """优先使用 1_最终渲染 / 1_终稿主视角白模 图作为作品卡片头图"""
    if track == "onsite":
        p = Path(folder_path) / "renders" / "1_终稿主视角白模.png"
        if p.exists():
            return str(p)
        return None
    render_images = find_render_images(folder_path)
    if render_images:
        for img in render_images:
            name = os.path.basename(img)
            if "最终渲染" in name or name.startswith("1_") or name.startswith("1-"):
                return img
        return render_images[0]
    images = _fast_rglob(folder_path, IMAGE_EXTENSIONS)
    return str(images[0]) if images else None


# ==============================================================================
# Word 文档定位与提取（支持智能保留高价值章节）
# ==============================================================================
def find_docx_file(folder_path: str) -> Optional[str]:
    if not folder_path or not os.path.exists(folder_path):
        return None
    docx_files = _fast_rglob(folder_path, [".docx"])
    if not docx_files:
        return None
    # 优先 04_作品论述文档 下的最大文件
    docx_files.sort(key=lambda x: (0 if "论述文档" in str(x.parent) else 1, -x.stat().st_size))
    return str(docx_files[0])


def extract_and_save_docx_images(docx_path: str, output_dir: str) -> List[str]:
    saved_images: List[str] = []
    try:
        doc = Document(docx_path)
        os.makedirs(output_dir, exist_ok=True)
        img_index = 0
        for rel in doc.part.rels.values():
            if "image" in rel.reltype:
                image_data = rel.target_part.blob
                content_type = rel.target_part.content_type
                ext = content_type.split("/")[-1] if content_type else "png"
                if ext == "jpeg":
                    ext = "jpg"
                img_path = os.path.join(output_dir, f"doc_img_{img_index}.{ext}")
                with open(img_path, "wb") as f:
                    f.write(image_data)
                saved_images.append(img_path)
                img_index += 1
    except Exception as e:
        logger.error(f"从 {docx_path} 提取图片失败: {e}")
    return saved_images


def smart_truncate_document(text: str, max_chars: int = 8000) -> str:
    """
    智能截断超长文档：保留前段核心内容 + 优先抽取含「AI工具使用声明」「分工」「总结」的关键段落，
    防止简单截断把末尾成员分工表和 AI 声明切掉。
    """
    if len(text) <= max_chars:
        return text

    head_budget = int(max_chars * 0.65)
    head = text[:head_budget]
    tail = text[head_budget:]

    keywords = ("AI", "人工智能", "分工", "工作量", "组长", "组员", "学号", "总结", "反思", "声明")
    key_lines = [line for line in tail.splitlines() if any(k in line for k in keywords)]
    key_block = "\n".join(key_lines)
    remain_budget = max_chars - head_budget - 100
    if len(key_block) > remain_budget:
        key_block = key_block[:remain_budget]

    if key_block:
        return f"{head}\n\n...[中段略，以下保留关键声明与分工段落]...\n{key_block}"
    return head + "...[截断]"


def extract_docx_content(docx_path: str, as_html: bool = False) -> str:
    if as_html:
        return _extract_docx_html(docx_path)
    return _extract_docx_text(docx_path)


def _extract_docx_text(docx_path: str) -> str:
    try:
        doc = Document(docx_path)
        full_text = []
        for para in doc.paragraphs:
            if para.text.strip():
                full_text.append(para.text.strip())
        for table in doc.tables:
            for row in table.rows:
                row_text = [cell.text.strip().replace("\n", " ") for cell in row.cells if cell.text.strip()]
                if row_text:
                    full_text.append(" | ".join(row_text))
        return "\n".join(full_text)
    except Exception as e:
        logger.error(f"读取 Word 失败 {docx_path}: {e}")
        return ""


def _extract_docx_html(docx_path: str) -> str:
    try:
        doc = Document(docx_path)
        html_parts = []
        image_cache = {}
        for rel in doc.part.rels.values():
            if "image" in rel.reltype:
                try:
                    image_data = rel.target_part.blob
                    mime = rel.target_part.content_type or "image/png"
                    b64_data = base64.b64encode(image_data).decode("utf-8")
                    image_cache[rel.rId] = f"data:{mime};base64,{b64_data}"
                except Exception:
                    pass

        for element in doc.element.body:
            if element.tag.endswith("p"):
                para_html = _process_paragraph(element, image_cache)
                if para_html:
                    html_parts.append(para_html)
            elif element.tag.endswith("tbl"):
                table_html = _process_table(element)
                if table_html:
                    html_parts.append(table_html)

        return "\n".join(html_parts) if html_parts else "<div class='empty-doc'>文档内容为空</div>"
    except Exception as e:
        return f"<div class='error-doc'>无法读取文档: {_escape_html(str(e))}</div>"


def _process_paragraph(para_element, image_cache: dict) -> str:
    from docx.oxml.ns import qn
    html_content = []
    seen_rids = set()

    for child in para_element.iter():
        if child.tag.endswith("}t"):
            text = child.text or ""
            if text.strip():
                html_content.append(_escape_html(text))
        elif child.tag.endswith("}blip"):
            embed_attr = child.get(qn("r:embed"))
            if embed_attr and embed_attr in image_cache and embed_attr not in seen_rids:
                seen_rids.add(embed_attr)
                html_content.append(f'<img src="{image_cache[embed_attr]}" class="doc-img max-w-full h-auto my-4 rounded shadow-sm" />')

    content = "".join(html_content).strip()
    return f"<p class='my-2 text-gray-700 leading-relaxed'>{content}</p>" if content else ""


def _process_table(table_element) -> str:
    rows_html = []
    for tr in table_element.iter():
        if tr.tag.endswith("}tr"):
            cells_html = []
            for tc in tr.iter():
                if tc.tag.endswith("}tc"):
                    cell_text = [_escape_html(t.text) for t in tc.iter() if t.tag.endswith("}t") and t.text]
                    cells_html.append(f"<td class='border border-gray-300 px-4 py-2'>{''.join(cell_text)}</td>")
            if cells_html:
                rows_html.append(f"<tr>{''.join(cells_html)}</tr>")
    if rows_html:
        return f"<div class='overflow-x-auto my-4'><table class='min-w-full border-collapse border border-gray-300'>{''.join(rows_html)}</table></div>"
    return ""


def _escape_html(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )
