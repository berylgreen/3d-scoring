# -*- coding: utf-8 -*-
"""
双轨制 / 配置驱动批量评分核心引擎
支持：
- 全量断点续跑（跳过已评分作品）
- 按轨道运行 (--track individual | group | all)
- 单作品精准重评 (--work-id <work_id>)，供 Web 端「AI 重评」直接调用
- 自动联动 Blender 5.3 FBX 几何体检并注入 Prompt
- 基于 RubricConfig 的强类型分数校验与边界裁剪
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPTS_ROOT = SCRIPT_DIR.parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from core.config import settings
from core.factory import LLMFactory
from core.logger import logger
from core.storage import get_storage
from core.data_loader import (
    sync_disk_to_db,
    find_docx_file,
    extract_docx_content,
    smart_truncate_document,
    find_render_images,
    find_effect_images,
    extract_and_save_docx_images,
    find_video_file,
    resolve_onsite_class_exam,
    save_onsite_exam_entry,
    normalize_weighted_items,
    format_weighted_rubric_for_prompt,
)
from tools.inspect_fbx import inspect_work_folder, format_fbx_metrics_for_prompt
from tools.render_onsite_fbx import (
    batch_render_onsite,
    render_and_inspect_onsite,
    format_onsite_metrics_for_prompt,
)
from batch_grader import prompts


def get_file_structure(directory: str, limit: int = 80) -> str:
    """递归列出关键文件结构（最多 limit 条）"""
    items: List[str] = []
    ignore = {"__pycache__", ".git", "Library", "node_modules"}
    try:
        for root, dirs, files in os.walk(directory):
            dirs[:] = [d for d in dirs if d not in ignore]
            rel_root = os.path.relpath(root, directory)
            for fn in sorted(files):
                if fn.startswith("~$"):
                    continue
                rel_path = fn if rel_root == "." else os.path.join(rel_root, fn)
                items.append(rel_path)
                if len(items) >= limit:
                    return "\n".join(items) + "\n...[更多文件已省略]"
    except Exception:
        pass
    return "\n".join(items) if items else "(空目录)"


class DualTrackEvaluator:
    def __init__(self, skip_fbx: bool = False):
        logger.info("正在初始化 LLM 客户端工厂...")
        self._factory = LLMFactory(config_path=str(SCRIPTS_ROOT / "config" / "settings.yaml"))
        self._thread_local = threading.local()
        self._exam_lock = threading.Lock()
        self._exam_cache: Dict[str, Dict[str, Any]] = {}
        self.storage = get_storage()
        self.skip_fbx = skip_fbx
        # 主线程预初始化一次，尽早暴露配置/Key 错误
        _ = self.llm

    def ensure_onsite_exam_checklist(self, class_name: str, force_regen: bool = False) -> Dict[str, Any]:
        """
        阶段 1（每班仅执行一次）：确保本班考题参考图已提取统一《构件核查清单》并持久化至 exams.yaml。
        - 已命中缓存且参考图指纹未变化：直接复用，不重复消耗 Token；
        - 首次出现的新班或参考图被替换：单独上传参考图调用 LLM 提取结构化清单并落盘。
        """
        cls_name = (class_name or "").strip()
        if not cls_name:
            return resolve_onsite_class_exam("")

        with self._exam_lock:
            if not force_regen and cls_name in self._exam_cache:
                return self._exam_cache[cls_name]

            exam_cfg = resolve_onsite_class_exam(cls_name)
            ref_img = exam_cfg.get("reference_image", "")
            if not ref_img or not os.path.exists(ref_img):
                logger.warning(f"  [考题参考图缺失] {cls_name} 未在现场考察目录找到匹配参考图，将不附加参考图进行评分。")
                self._exam_cache[cls_name] = exam_cfg
                return exam_cfg

            if not force_regen and not exam_cfg.get("needs_checklist_gen"):
                self._exam_cache[cls_name] = exam_cfg
                return exam_cfg

            logger.info(f"  [考题预分析] 正在基于 {os.path.basename(ref_img)} 为 {cls_name} 自动生成统一构件核查清单...")
            uploaded = None
            try:
                uploaded = self.llm.upload_file(ref_img, display_name=os.path.basename(ref_img))
                prompt = prompts.ONSITE_REFERENCE_ANALYSIS_PROMPT.format(
                    class_name=cls_name,
                    hint_title=exam_cfg.get("title") or cls_name,
                )
                item_schema = {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "max_score": {"type": "integer"},
                            "criteria": {"type": "string"},
                        },
                        "required": ["id", "name", "max_score", "criteria"],
                    },
                }
                schema = {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "overall_form_and_layout": {"type": "string"},
                        "main_structure": {"type": "string"},
                        "key_difficult_parts": {"type": "string"},
                        "details_and_accessories": {"type": "string"},
                        "checklist": {"type": "string"},
                        "structure_items": item_schema,
                        "detail_items": item_schema,
                    },
                    "required": ["title", "checklist", "structure_items", "detail_items"],
                }
                res = self.llm.generate_structured(prompt=prompt, schema=schema, files=[uploaded])
                gen_title = str(res.get("title") or exam_cfg.get("title") or f"{cls_name}现场考察").strip()
                gen_checklist = str(res.get("checklist") or "").strip()
                if not gen_checklist:
                    parts = [
                        f"整体大型与布局({res.get('overall_form_and_layout', '')})" if res.get("overall_form_and_layout") else "",
                        f"主体结构与比例({res.get('main_structure', '')})" if res.get("main_structure") else "",
                        f"核心难点部件({res.get('key_difficult_parts', '')})" if res.get("key_difficult_parts") else "",
                        f"细部与附属元素({res.get('details_and_accessories', '')})" if res.get("details_and_accessories") else "",
                    ]
                    gen_checklist = "；".join([p for p in parts if p])

                s_max = next((int(d.get("max", 35)) for d in settings.RUBRIC.get_dimensions("onsite") if d.get("key") == "structure_proportion"), 35)
                d_max = next((int(d.get("max", 35)) for d in settings.RUBRIC.get_dimensions("onsite") if d.get("key") == "details_props"), 35)
                gen_s_items = normalize_weighted_items(res.get("structure_items"), s_max, "S")
                gen_d_items = normalize_weighted_items(res.get("detail_items"), d_max, "D")

                if gen_checklist:
                    entry = {
                        "title": gen_title,
                        "reference_image": ref_img,
                        "image_sha256": exam_cfg.get("image_sha256", ""),
                        "auto_generated": True,
                        "checklist": gen_checklist,
                    }
                    if gen_s_items:
                        entry["structure_items"] = gen_s_items
                    if gen_d_items:
                        entry["detail_items"] = gen_d_items
                    saved_path = save_onsite_exam_entry(cls_name, entry)
                    logger.info(f"  [考题预分析完成] {cls_name} · {gen_title} (结构{len(gen_s_items)}项/细节{len(gen_d_items)}项) -> 已缓存至 {saved_path}")
                    exam_cfg = resolve_onsite_class_exam(cls_name)
            except Exception as e:
                logger.warning(f"  [考题预分析失败] {cls_name} 清单生成异常 ({e})，将降级为直接对照参考图评分。")
            finally:
                if uploaded is not None:
                    try:
                        self.llm.delete_file(uploaded)
                    except Exception:
                        pass

            self._exam_cache[cls_name] = exam_cfg
            return exam_cfg

    @property
    def llm(self):
        """每个线程持有独立 LLM 客户端，保证多线程并发评分线程安全"""
        inst = getattr(self._thread_local, "llm", None)
        if inst is None:
            inst = self._factory.create_llm()
            self._thread_local.llm = inst
        return inst

    def _prepare_document_and_images(self, work: Dict[str, Any]) -> tuple[str, List[str]]:
        folder_path = work["folder_path"]
        track = work["track"]

        docx_path = find_docx_file(folder_path)
        if docx_path:
            raw_text = extract_docx_content(docx_path, as_html=False)
            document_content = smart_truncate_document(raw_text, max_chars=8000)
        else:
            document_content = "未找到论述报告文档 (.docx)。"

        render_images = find_render_images(folder_path)
        extracted_from_doc = False
        if not render_images and docx_path:
            output_dir = os.path.join(folder_path, "从文档提取的图片")
            if not os.path.exists(output_dir) or not os.listdir(output_dir):
                extract_and_save_docx_images(docx_path, output_dir)
            render_images = find_render_images(folder_path)

        if render_images and any("从文档提取的图片" in img for img in render_images):
            extracted_from_doc = True

        penalty_key, penalty_cap = settings.RUBRIC.get_doc_penalty(track)
        if extracted_from_doc:
            document_content += (
                f"\n\n[系统特别提示]：该作品未按要求在 03_作品效果图 中独立提交图片，当前图片是从 Word 文档提取的。"
                f"请在 `{penalty_key}` 维度严格扣分，该项得分不得超过 {penalty_cap} 分。"
            )
        elif not render_images:
            video_path = find_video_file(folder_path) if settings.RUBRIC.supports_video else None
            if not video_path:
                document_content += (
                    "\n\n[严重警告]：该作品【完全没有提交任何视觉图片或视频】（连文档内也无图片）。"
                    "你无法看到任何实际三维成果，所有视觉与技术实现相关维度必须给 0 分，严禁凭文字自述给分！"
                )

        # 限制单次上传图片上限为 12 张，防止超出模型上下文/Token 限制
        return document_content, render_images[:12]

    def _ensure_fbx_metrics(self, work: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if self.skip_fbx or not settings.RUBRIC.supports_fbx_inspect:
            return work.get("fbx_metrics")
        if work.get("fbx_metrics") and work["fbx_metrics"].get("status") == "ok":
            return work["fbx_metrics"]

        logger.info(f"  [FBX体检] 正在使用 Blender 解析 {work['folder_name']} ...")
        metrics = inspect_work_folder(work["folder_path"])
        self.storage.save_fbx_metrics(work["work_id"], metrics)
        return metrics

    def grade_work(self, work: Dict[str, Any], clear_teacher_override: bool = False) -> Dict[str, Any]:
        track = work["track"]
        if track == "onsite":
            return self._grade_onsite_work(work, clear_teacher_override=clear_teacher_override)

        folder_path = work["folder_path"]

        fbx_metrics = self._ensure_fbx_metrics(work)
        fbx_metrics_text = format_fbx_metrics_for_prompt(fbx_metrics)
        document_content, render_images = self._prepare_document_and_images(work)
        file_list_str = get_file_structure(folder_path)

        # 上传媒体资源
        uploaded_files = []
        uploaded_video = None
        if settings.RUBRIC.supports_video:
            video_path = find_video_file(folder_path)
            if video_path:
                try:
                    uploaded_video = self.llm.upload_file(video_path)
                    uploaded_files.append(uploaded_video)
                except Exception as e:
                    logger.warning(f"  [警告] 视频上传失败: {e}")

        for img_path in render_images:
            try:
                display_name = os.path.basename(img_path)
                up_img = self.llm.upload_file(img_path, display_name=display_name)
                uploaded_files.append(up_img)
                logger.info(f"  [图片上传] {display_name}")
            except Exception as e:
                raise RuntimeError(f"图片上传失败，中止评分以防残缺出分 ({img_path}): {e}") from e

        try:
            scores_schema = settings.RUBRIC.build_json_schema_for_scores(track)
            if track == "individual":
                prompt = prompts.MODELING_2026_INDIVIDUAL_PROMPT.format(
                    target_name=work["folder_name"],
                    student_id=work.get("student_id") or "未解析",
                    student_name=work.get("student_name") or "未解析",
                    project_name=work.get("project_name") or work["folder_name"],
                    file_list_str=file_list_str,
                    fbx_metrics_text=fbx_metrics_text,
                    document_content=document_content,
                )
                schema = {
                    "type": "object",
                    "properties": {
                        "scores": scores_schema,
                        "uses_ai": {"type": "boolean"},
                        "ai_declaration": {"type": "string"},
                        "workload_comment": {"type": "string"},
                        "comments": {"type": "string"},
                    },
                    "required": ["scores", "uses_ai", "ai_declaration", "comments"],
                }
            else:
                known_names = [m["student_name"] for m in work.get("members", [])]
                prompt = prompts.MODELING_2026_GROUP_BONUS_PROMPT.format(
                    target_name=work["folder_name"],
                    known_names=known_names,
                    file_list_str=file_list_str,
                    fbx_metrics_text=fbx_metrics_text,
                    document_content=document_content,
                )
                schema = {
                    "type": "object",
                    "properties": {
                        "scores": scores_schema,
                        "uses_ai": {"type": "boolean"},
                        "ai_declaration": {"type": "string"},
                        "workload_comment": {"type": "string"},
                        "comments": {"type": "string"},
                        "members": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "student_id": {"type": "string"},
                                    "student_name": {"type": "string"},
                                    "role_description": {"type": "string"},
                                    "workload_percent": {"type": "number"},
                                    "individual_comment": {"type": "string"},
                                },
                                "required": ["student_name"],
                            },
                        },
                    },
                    "required": ["scores", "uses_ai", "comments", "members"],
                }

            result = self.llm.generate_structured(prompt=prompt, schema=schema, files=uploaded_files)

            # 强类型校验与边界裁剪（strict=True：缺维度或非法值抛错触发重试，禁止静默归零）
            cleaned_scores = settings.RUBRIC.validate_and_clamp_scores(track, result.get("scores"), strict=True)
            uses_ai = bool(result.get("uses_ai", False))
            ai_declaration = str(result.get("ai_declaration", "") or "")
            comments = str(result.get("comments", "") or "")
            workload_comment = str(result.get("workload_comment", "") or "")
            members = result.get("members") if track == "group" else None

            self.storage.save_ai_grading(
                work_id=work["work_id"],
                scores=cleaned_scores,
                comments=comments,
                workload_comment=workload_comment,
                uses_ai=uses_ai,
                ai_declaration=ai_declaration,
                members=members,
                clear_teacher_override=clear_teacher_override,
            )

            total = sum(cleaned_scores.values())
            logger.info(f"  [完成] {work['work_id']} -> 总分: {total}, uses_ai={uses_ai}")
            return {"work_id": work["work_id"], "total_score": total, "scores": cleaned_scores}
        finally:
            for uf in uploaded_files:
                try:
                    self.llm.delete_file(uf)
                except Exception:
                    pass

    def _grade_onsite_work(self, work: Dict[str, Any], clear_teacher_override: bool = False) -> Dict[str, Any]:
        """现场考察白模自动评分：自动触发 Blender 白模/线框渲染 + 分班考题对照评分"""
        onsite_meta = work.get("onsite_meta") or {}
        metrics = work.get("fbx_metrics")
        renders_dir = onsite_meta.get("renders_dir", "")
        missing_fourth_view = bool(renders_dir) and not os.path.exists(os.path.join(renders_dir, "6_终稿另一侧视角白模.png"))
        # 单作品 AI 重评复用已有体检与渲染图，仅在缺失/异常/缺视角时才补跑 Blender
        if not self.skip_fbx and (missing_fourth_view or not metrics or metrics.get("status") != "ok"):
            logger.info(f"  [现场出图与体检] Blender 正在渲染 {work['folder_name']} ...")
            metrics = render_and_inspect_onsite(onsite_meta)
            self.storage.save_fbx_metrics(work["work_id"], metrics)

        cls_name = work.get("class_name") or onsite_meta.get("class_name", "")
        exam_cfg = self.ensure_onsite_exam_checklist(cls_name)

        # Fail-Closed 1: 缺失本班考题参考图时拒绝出分，避免无参照盲评
        ref_img = exam_cfg.get("reference_image", "")
        if not ref_img or not os.path.exists(ref_img):
            raise RuntimeError(f"缺失 {cls_name or '当前班级'} 考题参考图，中止自动评分（Fail-Closed），请先在现场考察根目录补充参考图。")

        # Fail-Closed 2: Blender 体检/渲染系统异常时拒绝出分（学生确实未交 FBX 即 status=='missing' 允许继续走 0 分流程）
        m_status = (metrics or {}).get("status")
        if m_status not in ("ok", "missing"):
            raise RuntimeError(f"现场考察渲染/体检状态异常 (status={m_status}, err={(metrics or {}).get('error')})，中止自动评分（Fail-Closed）。")

        slots = find_effect_images(work["folder_path"], track="onsite", onsite_meta=onsite_meta)
        valid_slots = [s for s in slots if s.get("path") and os.path.exists(s["path"])]

        # Fail-Closed 3: 有有效 FBX 时必须具备全部渲染视角（0 号参考图 + 4 视角白模 + 双视角线框）
        if m_status == "ok":
            missing_slots = [s["label"] for s in slots if not (s.get("path") and os.path.exists(s["path"]))]
            if missing_slots:
                raise RuntimeError(f"现场考察必传视图缺失 {missing_slots}，中止自动评分（Fail-Closed），请先重新出图。")

        uploaded_files = []
        for slot in valid_slots:
            img_path = slot["path"]
            slot_label = slot.get("label") or os.path.basename(img_path)
            try:
                up = self.llm.upload_file(img_path, display_name=slot_label)
                uploaded_files.append(up)
                logger.info(f"  [现场图上传] {slot_label} ({os.path.basename(img_path)})")
            except Exception as e:
                raise RuntimeError(f"现场考察图片上传失败 ({slot_label}: {img_path})，中止自动评分（Fail-Closed）: {e}") from e

        try:
            onsite_metrics_text = format_onsite_metrics_for_prompt(metrics, onsite_meta)

            checklist_text = exam_cfg.get("checklist", "").strip()
            if not checklist_text:
                checklist_text = "未提供预设文字清单，请直接以第 1 张 0_考题参考图 为唯一视觉基准，自主识别该考题的整体大型与比例、主体结构、核心造型难点部件及细部附属元素并逐项核查。"

            s_items = exam_cfg.get("structure_items") or []
            d_items = exam_cfg.get("detail_items") or []
            weighted_block_raw = format_weighted_rubric_for_prompt(exam_cfg)
            weighted_rubric_block = f"\n{weighted_block_raw}\n" if weighted_block_raw else ""

            prompt = prompts.MODELING_2026_ONSITE_PROMPT.format(
                class_name=cls_name or "未知班级",
                exam_title=exam_cfg.get("title", "现场考察"),
                exam_checklist=checklist_text,
                weighted_rubric_block=weighted_rubric_block,
                student_id=work.get("student_id") or "未解析",
                student_name=work.get("student_name") or "未解析",
                onsite_metrics_text=onsite_metrics_text,
            )
            schema_props: Dict[str, Any] = {
                "scores": settings.RUBRIC.build_json_schema_for_scores("onsite"),
                "workload_comment": {"type": "string"},
                "comments": {"type": "string"},
            }
            schema_required = ["scores", "comments"]
            if s_items or d_items:
                schema_props["item_breakdown"] = {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "status": {"type": "string", "enum": ["完整", "部分", "缺失"]},
                            "score": {"type": "integer"},
                            "note": {"type": "string"},
                        },
                        "required": ["id", "status", "score"],
                    },
                }
                schema_required.append("item_breakdown")
            schema = {
                "type": "object",
                "properties": schema_props,
                "required": schema_required,
            }

            result = self.llm.generate_structured(prompt=prompt, schema=schema, files=uploaded_files)
            cleaned_scores = settings.RUBRIC.validate_and_clamp_scores("onsite", result.get("scores"), strict=True)
            comments = str(result.get("comments", "") or "")
            workload_comment = str(result.get("workload_comment", "") or "")

            # 若启用了构件级加权得分表，严格核验每项子分并由 Python 自动聚合求和，防止 LLM 口算漂移
            if s_items or d_items:
                raw_bd = result.get("item_breakdown")
                if not isinstance(raw_bd, list):
                    raise ValueError("启用构件级加权得分表时缺少 item_breakdown 数组")
                bd_map = {str(x.get("id") or "").strip(): x for x in raw_bd if isinstance(x, dict) and x.get("id")}
                detail_lines: List[str] = []

                def _sum_group(items_def: List[Dict[str, Any]], dim_key: str) -> int:
                    total_sub = 0
                    missing_ids = []
                    for it in items_def:
                        iid = it["id"]
                        imax = int(it["max_score"])
                        rec = bd_map.get(iid)
                        if rec is None or rec.get("score") is None:
                            missing_ids.append(iid)
                            continue
                        try:
                            sc = int(round(float(rec["score"])))
                        except (TypeError, ValueError):
                            raise ValueError(f"构件子项 {iid} 分值非法: {rec.get('score')!r}")
                        sc = max(0, min(imax, sc))
                        total_sub += sc
                        st_lbl = str(rec.get("status") or "").strip()
                        note = str(rec.get("note") or "").strip()
                        detail_lines.append(f"- [{iid}] {it['name']}: {sc}/{imax} ({st_lbl})" + (f" · {note}" if note else ""))
                    if missing_ids:
                        raise ValueError(f"item_breakdown 缺失子项 {missing_ids} (dim={dim_key})")
                    return total_sub

                if s_items:
                    cleaned_scores["structure_proportion"] = _sum_group(s_items, "structure_proportion")
                if d_items:
                    cleaned_scores["details_props"] = _sum_group(d_items, "details_props")
                if detail_lines:
                    comments = (comments + "\n\n【构件级核查明细】\n" + "\n".join(detail_lines)).strip()

            self.storage.save_ai_grading(
                work_id=work["work_id"],
                scores=cleaned_scores,
                comments=comments,
                workload_comment=workload_comment,
                uses_ai=False,
                ai_declaration="机房断网实操",
                clear_teacher_override=clear_teacher_override,
            )
            total = sum(cleaned_scores.values())
            logger.info(f"  [完成] {work['work_id']} -> 现场考察分: {total}")
            return {"work_id": work["work_id"], "total_score": total, "scores": cleaned_scores}
        finally:
            for uf in uploaded_files:
                try:
                    self.llm.delete_file(uf)
                except Exception:
                    pass


def run_batch(
    track: str = "all",
    work_id: Optional[str] = None,
    regrade: bool = False,
    skip_fbx: bool = False,
    max_workers: Optional[int] = None,
):
    logger.info("=" * 60)
    logger.info(f"3D 评分系统 [{settings.RUBRIC.name}]")
    logger.info(f"数据库: {settings.DB_PATH}")
    logger.info("=" * 60)

    if not settings.ENABLE_LLM_GRADING:
        logger.info("大模型评分已禁用 (enable_llm_grading=false)。")
        return

    if track == "all":
        tracks = ["individual", "group"] + (["onsite"] if settings.RUBRIC.has_onsite_track else [])
    else:
        tracks = [track]

    storage = get_storage()
    if work_id:
        target = storage.get_work(work_id)
        if not target:
            synced = sync_disk_to_db(tracks=tracks)
            logger.info(f"数据库中未命中 {work_id}，已回退同步磁盘作品入库: {synced} 个")
            target = storage.get_work(work_id)
        if not target:
            raise ValueError(f"数据库中未找到 work_id={work_id}")
        todo = [target]
    else:
        synced = sync_disk_to_db(tracks=tracks)
        logger.info(f"已同步磁盘作品入库: {synced} 个")
        all_works = []
        for t in tracks:
            all_works.extend(storage.list_works(track=t))
        todo = all_works if regrade else [w for w in all_works if not w["graded"]]

    logger.info(f"本次待评分数量: {len(todo)}")
    if not todo:
        return

    # 阶段 A（批量模式）：先统一执行现场考察两阶段预处理（并发 Blender + 单会话 3ds Max 批检）
    onsite_preprocessed = False
    if not skip_fbx and len(todo) > 1:
        onsite_todo = [w for w in todo if w["track"] == "onsite"]
        if onsite_todo:
            updated_metrics = batch_render_onsite(force=regrade, target_works=onsite_todo)
            for w in onsite_todo:
                if w["work_id"] in updated_metrics:
                    w["fbx_metrics"] = updated_metrics[w["work_id"]]
                else:
                    fresh = storage.get_work(w["work_id"])
                    if fresh:
                        w["fbx_metrics"] = fresh.get("fbx_metrics")
            onsite_preprocessed = True

    workers = max(1, int(max_workers if max_workers is not None else settings.LLM_CONCURRENCY))
    clear_override = bool(work_id or regrade)

    # 批量 onsite 已完成两阶段预处理，LLM 阶段无需重复出图
    evaluator = DualTrackEvaluator(skip_fbx=(skip_fbx or (onsite_preprocessed and all(w["track"] == "onsite" for w in todo))))

    # 阶段 A0：对本次涉及的现场考察班级，预先完成分班参考图清单提取与缓存（每班仅 1 次）
    onsite_classes = sorted({
        (w.get("class_name") or (w.get("onsite_meta") or {}).get("class_name", "")).strip()
        for w in todo
        if w.get("track") == "onsite"
    } - {""})
    for cls_name in onsite_classes:
        evaluator.ensure_onsite_exam_checklist(cls_name)

    def _grade_with_retry(work: Dict[str, Any], max_retries: int = 2) -> Optional[Dict[str, Any]]:
        last_err = None
        for attempt in range(1, max_retries + 1):
            try:
                return evaluator.grade_work(work, clear_teacher_override=clear_override)
            except Exception as e:
                last_err = e
                if attempt < max_retries:
                    wait_s = 3 * attempt
                    logger.warning(f"  [重试 {attempt}/{max_retries - 1}] {work['work_id']} 失败 ({e})，{wait_s}s 后重试...")
                    time.sleep(wait_s)
        logger.error(f"评分失败 {work['work_id']}: {last_err}")
        traceback.print_exc()
        return None

    # 阶段 B：LLM 并发评分（单作品或 workers=1 时保持串行）
    if workers <= 1 or len(todo) == 1:
        for idx, work in enumerate(todo, 1):
            logger.info(f"\n[{idx}/{len(todo)}] Processing: {work['work_id']}")
            res = _grade_with_retry(work)
            if work_id and res is None:
                raise RuntimeError(f"单作品重评失败: {work['work_id']}")
            if idx < len(todo) and settings.API_DELAY_SECONDS > 0:
                logger.info(f"  [延时] 等待 {settings.API_DELAY_SECONDS} 秒...")
                time.sleep(settings.API_DELAY_SECONDS)
    else:
        logger.info(f"[阶段B LLM并发评分] 启动 {workers} 个并发线程处理 {len(todo)} 份作品...")
        done_cnt = 0
        ok_cnt = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fut_map = {}
            for idx, work in enumerate(todo):
                # 轻微错峰提交，避免首波瞬间并发洪峰触发限流
                if idx > 0 and idx < workers and settings.API_DELAY_SECONDS > 0:
                    time.sleep(min(1.0, settings.API_DELAY_SECONDS * 0.5))
                fut_map[pool.submit(_grade_with_retry, work)] = work

            for fut in as_completed(fut_map):
                w = fut_map[fut]
                done_cnt += 1
                res = fut.result()
                if res is not None:
                    ok_cnt += 1
                    logger.info(f"[{done_cnt}/{len(todo)}] 已完成 {w['work_id']} -> {res.get('total_score')}")
                else:
                    logger.error(f"[{done_cnt}/{len(todo)}] 失败 {w['work_id']}")
        logger.info(f"[LLM并发评分结束] 成功 {ok_cnt}/{len(todo)}")


def main():
    parser = argparse.ArgumentParser(description="双轨制 3D 作品批量评分程序")
    parser.add_argument("--track", choices=["all", "individual", "group", "onsite"], default="all", help="评分轨道")
    parser.add_argument("--work-id", default=None, help="仅对指定 work_id 执行重评")
    parser.add_argument("--regrade", action="store_true", help="忽略已有进度强制重评")
    parser.add_argument("--skip-fbx", action="store_true", help="跳过 FBX Blender 几何体检")
    parser.add_argument("--workers", type=int, default=None, help="LLM 并发线程数（默认读取 config.yaml llm_concurrency）")
    args = parser.parse_args()

    run_batch(
        track=args.track,
        work_id=args.work_id,
        regrade=args.regrade,
        skip_fbx=args.skip_fbx,
        max_workers=args.workers,
    )


if __name__ == "__main__":
    main()
