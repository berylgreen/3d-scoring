# -*- coding: utf-8 -*-
"""
3D 评分管理 Web 系统（双轨制 + SQLite + Rubric 配置驱动 + 安全加固版）
"""

import os
import subprocess
import sys
import threading
from collections import deque
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file

from core.config import settings
from core.data_loader import (
    extract_docx_content,
    find_docx_file,
    find_effect_images,
    find_fbx_files,
    find_primary_max_file,
    find_source_3d_files,
    find_thumbnail,
    find_video_file,
    sync_disk_to_db,
)
from core.storage import get_storage
from tools.inspect_fbx import inspect_work_folder
from tools.max_reexport_fbx import export_fbx_from_max
from tools.render_onsite_fbx import render_and_inspect_onsite
from tools.detect_onsite_plagiarism import detect_onsite_similarity_map

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
app.config["TEMPLATES_AUTO_RELOAD"] = True

# 全局批处理任务状态（防止并发重复触发，支持 Web 端实时轮询进度与日志）
_job_lock = threading.Lock()
_dialog_lock = threading.Lock()
_fbx_task_lock = threading.Lock()
_fbx_task_state = {
    "max_export_work_id": None,
    "inspecting_work_ids": set(),
}
_regrade_task_lock = threading.Lock()
_regrade_task_state = {
    "seq": 0,
    "tasks": {},
}
_track_sync_locks = {
    "individual": threading.Lock(),
    "group": threading.Lock(),
    "onsite": threading.Lock(),
}


def _get_work_regrade_status(work_id: str) -> dict:
    with _regrade_task_lock:
        task = _regrade_task_state["tasks"].get(work_id)
        if not task:
            return {
                "running": False,
                "status": "idle",
                "started_at": "",
                "finished_at": "",
                "error": "",
                "seq": 0,
            }
        return dict(task)


def _run_regrade_worker(work_id: str, track: str, seq: int) -> None:
    grader_script = settings.BATCH_GRADER_DIR / "grader_app.py"
    status = "failed"
    error = ""
    try:
        proc = subprocess.run(
            [sys.executable, str(grader_script), "--track", track, "--work-id", work_id],
            cwd=str(settings.SCRIPTS_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        if proc.returncode == 0:
            status = "success"
        else:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            error = f"重评脚本退出异常 (code={proc.returncode}): {detail}"
    except subprocess.TimeoutExpired:
        error = "AI 重评超时 (300s)"
    except Exception as e:
        error = str(e)
    finally:
        finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _regrade_task_lock:
            cur = _regrade_task_state["tasks"].get(work_id)
            if cur and cur.get("seq") == seq:
                cur["running"] = False
                cur["status"] = status
                cur["finished_at"] = finished_at
                cur["error"] = error


def _get_work_fbx_task_status(work_id: str) -> dict:
    with _fbx_task_lock:
        export_wid = _fbx_task_state["max_export_work_id"]
        inspecting = work_id in _fbx_task_state["inspecting_work_ids"]
    return {
        "exporting": export_wid == work_id,
        "inspecting": inspecting,
        "global_max_exporting": export_wid is not None,
        "max_export_work_id": export_wid,
    }
_job_state = {
    "proc": None,
    "running": False,
    "track": "",
    "mode": "",
    "started_at": "",
    "finished_at": "",
    "returncode": None,
    "logs": deque(maxlen=200),
}


def _stream_job_output(proc: subprocess.Popen):
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.rstrip("\r\n")
            if text:
                with _job_lock:
                    _job_state["logs"].append(text)
        proc.wait()
    finally:
        with _job_lock:
            _job_state["running"] = False
            _job_state["returncode"] = proc.returncode
            _job_state["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _job_state["proc"] = None


def _is_path_allowed(target_path: str) -> bool:
    """严格白名单校验，防止通过 /api/open-file 或 /api/open-folder 执行任意本机文件"""
    if not target_path:
        return False
    try:
        resolved = Path(target_path).resolve()
        for root in settings.get_allowed_roots():
            try:
                if resolved.is_relative_to(root):
                    return True
            except AttributeError:
                if str(resolved).lower().startswith(str(root).lower()):
                    return True
    except Exception:
        return False
    return False


# ==============================================================================
# 页面路由
# ==============================================================================
@app.route("/")
def index():
    track = request.args.get("track", "individual")
    if track not in ("individual", "group", "onsite"):
        track = "individual"
    return render_template(
        "index.html",
        track=track,
        rubric_name=settings.RUBRIC.name,
        data_dir=str(settings.DATA_DIR),
    )


@app.route("/students")
def students():
    return render_template(
        "students.html",
        rubric_name=settings.RUBRIC.name,
        data_dir=str(settings.DATA_DIR),
        bonus_weight=settings.RUBRIC.bonus_weight,
        onsite_weight=settings.RUBRIC.onsite_weight,
    )


@app.route("/detail/<path:work_id>")
def detail(work_id):
    storage = get_storage()
    work = storage.get_work(work_id)
    if not work:
        return redirect("/")
    return render_template(
        "detail.html",
        work_id=work_id,
        track=work["track"],
        rubric_name=settings.RUBRIC.name,
    )


# ==============================================================================
# 核心 REST API
# ==============================================================================
@app.route("/api/rubric")
def api_rubric():
    return jsonify({"success": True, "data": settings.RUBRIC.to_frontend_dict()})


def _pick_local_path(kind: str, initial: str = "", title: str = "") -> str:
    """调用本机 Tk 文件/目录选择对话框（仅限本机桌面 Web 控制台）"""
    import tkinter as tk
    from tkinter import filedialog

    with _dialog_lock:
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass

        initial_dir = str(settings.PROJECT_ROOT)
        if initial:
            cand = Path(initial)
            if cand.is_dir():
                initial_dir = str(cand)
            elif cand.parent.is_dir():
                initial_dir = str(cand.parent)

        try:
            if kind == "dir":
                selected = filedialog.askdirectory(
                    parent=root,
                    title=title or "选择目录",
                    initialdir=initial_dir,
                )
            else:
                selected = filedialog.askopenfilename(
                    parent=root,
                    title=title or "选择可执行文件",
                    initialdir=initial_dir,
                    filetypes=[
                        ("可执行程序", "*.exe"),
                        ("所有文件", "*.*"),
                    ],
                )
        finally:
            root.destroy()
        return selected or ""


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        return jsonify({
            "success": True,
            "config": settings.to_editable_dict(),
            "rubric_profiles": settings.list_rubric_profiles(),
        })

    with _job_lock:
        if _job_state["running"]:
            return jsonify({"success": False, "error": "后台评分/出图任务正在运行，请先停止任务再修改配置"}), 409

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "无效的请求体"}), 400

    # 校验可选配置集
    rubric_profile = str(payload.get("rubric_profile", settings.RUBRIC_PROFILE)).strip()
    available_ids = {p["id"] for p in settings.list_rubric_profiles()}
    if rubric_profile not in available_ids:
        return jsonify({"success": False, "error": f"无效的评分配置集: {rubric_profile}"}), 400

    data_dir = str(payload.get("data_dir", "")).strip()
    if not data_dir:
        return jsonify({"success": False, "error": "数据目录 (data_dir) 不能为空"}), 400

    def _parse_optional_weight(raw_val, field_label):
        if raw_val is None or str(raw_val).strip() == "":
            return ""
        try:
            v = float(raw_val)
        except (TypeError, ValueError):
            raise ValueError(f"{field_label} 必须是数字")
        if v < 0 or v > 1:
            raise ValueError(f"{field_label} 应在 0 到 1 之间")
        return v

    def _parse_int_range(raw_val, field_label, min_val, max_val):
        try:
            v = int(raw_val)
        except (TypeError, ValueError):
            raise ValueError(f"{field_label} 必须是整数")
        if v < min_val or v > max_val:
            raise ValueError(f"{field_label} 应在 {min_val} 到 {max_val} 之间")
        return v

    try:
        onsite_weight = _parse_optional_weight(payload.get("onsite_weight"), "现场考察权重 (onsite_weight)")
        bonus_weight = _parse_optional_weight(payload.get("bonus_weight"), "小组附加分系数 (bonus_weight)")
        api_delay_seconds = _parse_int_range(payload.get("api_delay_seconds", settings.API_DELAY_SECONDS), "API 间隔秒数", 0, 60)
        llm_concurrency = _parse_int_range(payload.get("llm_concurrency", settings.LLM_CONCURRENCY), "LLM 并发数", 1, 32)
        blender_concurrency = _parse_int_range(payload.get("blender_concurrency", settings.BLENDER_CONCURRENCY), "Blender 并发数", 1, 16)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400

    updates = {
        "rubric_profile": rubric_profile,
        "data_dir": data_dir,
        "onsite_weight": onsite_weight,
        "bonus_weight": bonus_weight,
        "blender_exe": str(payload.get("blender_exe", settings.BLENDER_EXE)).strip(),
        "maxbatch_exe": str(payload.get("maxbatch_exe", settings.MAXBATCH_EXE)).strip(),
        "enable_llm_grading": bool(payload.get("enable_llm_grading", settings.ENABLE_LLM_GRADING)),
        "api_delay_seconds": api_delay_seconds,
        "llm_concurrency": llm_concurrency,
        "blender_concurrency": blender_concurrency,
    }

    try:
        saved = settings.save_editable_config(updates)
        return jsonify({
            "success": True,
            "config": saved,
            "rubric_profiles": settings.list_rubric_profiles(),
        })
    except Exception as e:
        return jsonify({"success": False, "error": f"保存配置失败: {e}"}), 500


@app.route("/api/pick-path", methods=["POST"])
def api_pick_path():
    payload = request.get_json(silent=True) or {}
    kind = str(payload.get("kind", "dir"))
    if kind not in ("dir", "file"):
        return jsonify({"success": False, "error": f"无效的选择类型: {kind}"}), 400
    initial = str(payload.get("initial", "")).strip()
    title = str(payload.get("title", "")).strip()
    try:
        selected = _pick_local_path(kind, initial=initial, title=title)
        return jsonify({"success": True, "path": selected})
    except Exception as e:
        return jsonify({"success": False, "error": f"打开选择对话框失败: {e}"}), 500


@app.route("/api/sync", methods=["POST"])
def api_sync():
    try:
        payload = request.get_json(silent=True) or {}
        track = payload.get("track")
        if track in ("individual", "group", "onsite"):
            with _track_sync_locks[track]:
                count = sync_disk_to_db(tracks=[track])
        else:
            count = 0
            target_tracks = ["individual", "group"]
            if settings.RUBRIC.has_onsite_track:
                target_tracks.append("onsite")
            for t in target_tracks:
                with _track_sync_locks[t]:
                    count += sync_disk_to_db(tracks=[t])
        return jsonify({"success": True, "synced_count": count})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/grading/start", methods=["POST"])
def api_grading_start():
    """在后台子进程启动批量 AI 评分或仅 FBX 出图/体检"""
    payload = request.get_json(silent=True) or {}
    track = str(payload.get("track", "all"))
    if track not in ("all", "individual", "group", "onsite"):
        return jsonify({"success": False, "error": f"无效的轨道参数: {track}"}), 400

    mode = str(payload.get("mode", "grade"))
    if mode not in ("grade", "inspect_only"):
        return jsonify({"success": False, "error": f"无效的运行模式: {mode}"}), 400

    regrade = bool(payload.get("regrade", False))
    runner = settings.SCRIPTS_DIR / "run_3d_scoring.py"
    if not runner.exists():
        return jsonify({"success": False, "error": f"找不到评分入口脚本: {runner}"}), 500

    cmd = [sys.executable, "-u", str(runner), "--track", track]
    if mode == "inspect_only":
        cmd.append("--inspect-only")
    if regrade:
        cmd.append("--regrade")

    with _job_lock:
        if _job_state["running"]:
            return jsonify({"success": False, "error": "已有评分/体检任务正在运行中，请先等待完成或停止当前任务"}), 409

        _job_state["logs"].clear()
        _job_state["logs"].append(f"[WEB] 启动任务: {' '.join(cmd)}")
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            cmd,
            cwd=str(settings.PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        _job_state["proc"] = proc
        _job_state["running"] = True
        _job_state["track"] = track
        _job_state["mode"] = mode
        _job_state["started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _job_state["finished_at"] = ""
        _job_state["returncode"] = None

    threading.Thread(target=_stream_job_output, args=(proc,), daemon=True).start()
    return jsonify({"success": True, "track": track, "mode": mode})


@app.route("/api/grading/status")
def api_grading_status():
    """查询后台评分/体检任务状态、实时日志与当前轨道完成进度"""
    track = request.args.get("track", "")
    storage = get_storage()
    works = storage.list_works(track=track if track in ("individual", "group", "onsite") else None)
    total_count = len(works)
    graded_count = sum(1 for w in works if w.get("graded"))
    inspected_count = sum(1 for w in works if (w.get("fbx_metrics") or {}).get("status") == "ok")

    with _job_lock:
        return jsonify({
            "success": True,
            "running": _job_state["running"],
            "track": _job_state["track"],
            "mode": _job_state["mode"],
            "started_at": _job_state["started_at"],
            "finished_at": _job_state["finished_at"],
            "returncode": _job_state["returncode"],
            "logs": list(_job_state["logs"])[-80:],
            "progress": {
                "total": total_count,
                "graded": graded_count,
                "inspected": inspected_count,
            },
        })


@app.route("/api/grading/stop", methods=["POST"])
def api_grading_stop():
    """温和终止正在运行的后台评分任务（已完成的进度已安全落库）"""
    with _job_lock:
        proc = _job_state.get("proc")
        if not _job_state["running"] or proc is None:
            return jsonify({"success": False, "error": "当前没有正在运行的任务"}), 400
        _job_state["logs"].append("[WEB] 收到手动停止指令，正在终止子进程...")
        try:
            proc.terminate()
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500
    return jsonify({"success": True})


def _attach_risk_metadata(works: list[dict], all_onsite_works: list[dict] | None = None) -> None:
    """为作品附加高风险复核标签 (risk_flags) 与同班疑似几何雷同对象 (similar_peers)"""
    onsite_pool = all_onsite_works if all_onsite_works is not None else [w for w in works if w.get("track") == "onsite"]
    sim_map = detect_onsite_similarity_map(onsite_pool) if onsite_pool else {}

    for w in works:
        flags: list[str] = []
        total = float(w.get("total_score") or 0)
        if w.get("graded"):
            if total >= 90:
                flags.append("high_score")
            elif total <= 65:
                flags.append("low_score")

        peers = sim_map.get(w["work_id"], [])
        if peers:
            flags.append("suspected_duplicate")

        if w.get("track") == "onsite":
            om = w.get("onsite_meta") or {}
            if om and not om.get("has_final", True):
                flags.append("draft_only")
            m = w.get("fbx_metrics") or {}
            if (m.get("hidden_outliers") or []) or (m.get("hidden_ref_planes") or []):
                flags.append("cleaned_scene")

        w["risk_flags"] = flags
        w["similar_peers"] = peers


@app.route("/api/works")
def api_works():
    track = request.args.get("track", "individual")
    if track not in ("individual", "group", "onsite", "all"):
        track = "individual"

    storage = get_storage()
    works = storage.list_works(track=None if track == "all" else track)
    if not works:
        # 仅按当前请求轨道做增量同步，避免空轨道（如尚未提交的小组作品）误触发全量 SMB/现场考察扫描
        if track in _track_sync_locks:
            with _track_sync_locks[track]:
                works = storage.list_works(track=track)
                if not works:
                    sync_disk_to_db(tracks=[track])
                    works = storage.list_works(track=track)
        else:
            sync_disk_to_db()
            works = storage.list_works(track=None)

    _attach_risk_metadata(works)
    works.sort(key=lambda x: (x.get("total_score", 0), x.get("folder_name", "")), reverse=True)
    return jsonify({"success": True, "data": works})


@app.route("/api/students")
def api_students():
    storage = get_storage()
    if not storage.list_works():
        sync_disk_to_db()

    students_list = storage.get_aggregated_students()
    sort_type = request.args.get("sort", "final_desc")

    sort_map = {
        "final_desc": (lambda x: x["final_score"], True),
        "final_asc": (lambda x: x["final_score"], False),
        "ind_desc": (lambda x: x["individual_score"], True),
        "ind_asc": (lambda x: x["individual_score"], False),
        "onsite_desc": (lambda x: x["onsite_score"], True),
        "onsite_asc": (lambda x: x["onsite_score"], False),
        "group_desc": (lambda x: x["group_score"], True),
        "group_asc": (lambda x: x["group_score"], False),
        "bonus_desc": (lambda x: x["bonus_score"], True),
        "bonus_asc": (lambda x: x["bonus_score"], False),
        "id_asc": (lambda x: x["student_id"], False),
        "id_desc": (lambda x: x["student_id"], True),
        "name_asc": (lambda x: x["student_name"], False),
        "name_desc": (lambda x: x["student_name"], True),
    }
    key_fn, rev = sort_map.get(sort_type, (lambda x: x["final_score"], True))
    students_list.sort(key=key_fn, reverse=rev)

    return jsonify({
        "success": True,
        "students": students_list,
        "total": len(students_list),
        "onsite_weight": settings.RUBRIC.onsite_weight,
        "bonus_weight": settings.RUBRIC.bonus_weight,
        "cap_total_score": settings.RUBRIC.cap_total_score,
    })


@app.route("/api/work/<path:work_id>")
def api_work_detail(work_id):
    storage = get_storage()
    work = storage.get_work(work_id)
    if not work:
        return jsonify({"success": False, "error": "Not found"}), 404

    folder_path = work["folder_path"]
    track = work["track"]
    if track == "onsite":
        _attach_risk_metadata([work], all_onsite_works=storage.list_works(track="onsite"))
    else:
        _attach_risk_metadata([work], all_onsite_works=[])

    docx_path = find_docx_file(folder_path) if track != "onsite" else None
    docx_html = extract_docx_content(docx_path, as_html=True) if docx_path else (
        "<p class='text-gray-500 italic'>现场考察为机房白模实操，无需提交论述文档。</p>"
        if track == "onsite"
        else "<p class='text-gray-500 italic'>未找到论述报告文档 (.docx)</p>"
    )

    effect_slots = find_effect_images(folder_path, track=track, onsite_meta=work.get("onsite_meta"))
    effect_images_meta = [
        {
            "index": slot["index"],
            "label": slot["label"],
            "url": f"/api/image/{work_id}/{slot['index']}" if slot["path"] else "",
        }
        for slot in effect_slots
    ]

    fbx_entries = []
    if track == "onsite":
        om = work.get("onsite_meta") or {}
        if om.get("final_fbx") and os.path.exists(om["final_fbx"]):
            fbx_entries.append({
                "stage": "final",
                "label": "终稿 FBX" if om.get("has_final", True) else "初稿兜底 FBX",
                "name": os.path.basename(om["final_fbx"]),
                "size_mb": round(os.path.getsize(om["final_fbx"]) / (1024 * 1024), 2),
                "url": f"/api/fbx/{work_id}?stage=final",
            })
        elif om.get("draft_fbx") and os.path.exists(om["draft_fbx"]):
            fbx_entries.append({
                "stage": "draft",
                "label": "初稿 FBX",
                "name": os.path.basename(om["draft_fbx"]),
                "size_mb": round(os.path.getsize(om["draft_fbx"]) / (1024 * 1024), 2),
                "url": f"/api/fbx/{work_id}?stage=draft",
            })
    else:
        fbx_list = find_fbx_files(folder_path)
        if fbx_list:
            fp = fbx_list[0]
            fbx_entries.append({
                "stage": "final",
                "label": "作品 FBX",
                "name": os.path.basename(fp),
                "size_mb": round(os.path.getsize(fp) / (1024 * 1024), 2),
                "url": f"/api/fbx/{work_id}?stage=final",
            })

    media = {
        "effect_images": effect_images_meta,
        "source_files": find_source_3d_files(
            folder_path,
            track=track,
            onsite_meta=work.get("onsite_meta"),
        ),
        "fbx_files": fbx_entries,
    }
    if settings.RUBRIC.supports_video:
        video_path = find_video_file(folder_path)
        if video_path:
            media["video_url"] = f"/api/video/{work_id}"

    return jsonify({
        "success": True,
        "work": work,
        "rubric": settings.RUBRIC.to_frontend_dict(),
        "document_html": docx_html,
        "media": media,
        "task_status": _get_work_fbx_task_status(work_id),
        "regrade_status": _get_work_regrade_status(work_id),
    })


@app.route("/api/work/<path:work_id>/fbx-task-status")
def api_work_fbx_task_status(work_id):
    return jsonify({
        "success": True,
        "task_status": _get_work_fbx_task_status(work_id),
    })


@app.route("/api/work/<path:work_id>/regrade-status")
def api_work_regrade_status(work_id):
    return jsonify({
        "success": True,
        "regrade_status": _get_work_regrade_status(work_id),
    })


@app.route("/api/work/<path:work_id>/update", methods=["POST"])
def api_work_update(work_id):
    payload = request.get_json(silent=True) or {}
    storage = get_storage()
    ok = storage.save_teacher_update(
        work_id=work_id,
        scores=payload.get("scores", {}),
        comments=str(payload.get("comments", "")),
        uses_ai=payload.get("uses_ai"),
        members=payload.get("members"),
    )
    if not ok:
        return jsonify({"success": False, "error": "Work not found"}), 404
    return jsonify({"success": True})


@app.route("/api/work/<path:work_id>/inspect-fbx", methods=["POST"])
def api_work_inspect_fbx(work_id):
    storage = get_storage()
    work = storage.get_work(work_id)
    if not work:
        return jsonify({"success": False, "error": "Work not found"}), 404

    with _fbx_task_lock:
        if _fbx_task_state["max_export_work_id"] == work_id:
            return jsonify({"success": False, "error": "当前作品正在执行 Max 导出 FBX，请等待完成后再体检"}), 409
        if work_id in _fbx_task_state["inspecting_work_ids"]:
            return jsonify({"success": False, "error": "当前作品正在体检中，请勿重复点击"}), 409
        _fbx_task_state["inspecting_work_ids"].add(work_id)

    payload = request.get_json(silent=True) or {}
    enable_clean = bool(payload.get("enable_clean", True))

    try:
        if work["track"] == "onsite":
            metrics = render_and_inspect_onsite(work.get("onsite_meta") or {}, enable_clean=enable_clean)
        else:
            metrics = inspect_work_folder(work["folder_path"])
        storage.save_fbx_metrics(work_id, metrics)
        return jsonify({"success": True, "fbx_metrics": metrics})
    finally:
        with _fbx_task_lock:
            _fbx_task_state["inspecting_work_ids"].discard(work_id)


@app.route("/api/work/<path:work_id>/export-fbx-from-max", methods=["POST"])
def api_work_export_fbx_from_max(work_id):
    """调用 3ds Max 脚本从 .max 源文件导出四边面 FBX，并默认联动执行一次几何体检"""
    storage = get_storage()
    work = storage.get_work(work_id)
    if not work:
        return jsonify({"success": False, "error": "Work not found"}), 404

    max_file = find_primary_max_file(
        work["folder_path"],
        track=work["track"],
        onsite_meta=work.get("onsite_meta"),
    )
    if not max_file or not os.path.exists(max_file):
        return jsonify({"success": False, "error": "未找到可用的 .max 源文件（仅提交了其他格式或源文件缺失）"}), 400

    with _fbx_task_lock:
        if _fbx_task_state["max_export_work_id"] is not None:
            return jsonify({"success": False, "error": "已有 3ds Max 导出任务正在运行，请等待当前导出完成后重试"}), 409
        if work_id in _fbx_task_state["inspecting_work_ids"]:
            return jsonify({"success": False, "error": "当前作品正在体检中，请等待体检完成后再导出"}), 409
        _fbx_task_state["max_export_work_id"] = work_id

    payload = request.get_json(silent=True) or {}
    auto_inspect = bool(payload.get("auto_inspect", True))
    enable_clean = bool(payload.get("enable_clean", True))

    try:
        export_res = export_fbx_from_max(max_file=max_file, timeout_sec=240)
        status = export_res.get("status", "error")
        out_fbx = export_res.get("out_fbx", "")

        if status != "reexported" or not out_fbx or not os.path.exists(out_fbx):
            err_map = {
                "no_maxbatch": export_res.get("error") or "未找到 3ds Max 可执行文件，请检查 config.yaml",
                "missing_max": "未找到可用的 .max 源文件",
                "load_failed": f"3ds Max 打开场景失败: {os.path.basename(max_file)}",
                "export_failed": f"3ds Max 导出 FBX 失败: {os.path.basename(max_file)}",
                "timeout": "3ds Max 导出超时 (240s)",
            }
            err_msg = err_map.get(status) or export_res.get("error") or f"导出异常 (status={status})"
            return jsonify({"success": False, "error": err_msg, "status": status}), 500

        onsite_meta = work.get("onsite_meta") or {}
        if work["track"] == "onsite":
            updated_meta = storage.update_onsite_meta(work_id, {"final_fbx": out_fbx})
            if updated_meta is not None:
                onsite_meta = updated_meta

        metrics = work.get("fbx_metrics")
        if auto_inspect:
            if work["track"] == "onsite":
                metrics = render_and_inspect_onsite(onsite_meta, allow_max_reexport=False, enable_clean=enable_clean)
            else:
                metrics = inspect_work_folder(work["folder_path"])
            if metrics and metrics.get("status") == "ok" and export_res.get("turbo_count", 0) > 0:
                metrics["turbosmooth_replaced"] = True
                metrics["turbosmooth_count"] = export_res.get("turbo_count", 0)
            storage.save_fbx_metrics(work_id, metrics)

        return jsonify({
            "success": True,
            "max_file": os.path.basename(max_file),
            "out_fbx": os.path.basename(out_fbx),
            "turbo_count": export_res.get("turbo_count", 0),
            "replaced_objects": export_res.get("replaced_objects", 0),
            "fbx_metrics": metrics,
        })
    finally:
        with _fbx_task_lock:
            if _fbx_task_state["max_export_work_id"] == work_id:
                _fbx_task_state["max_export_work_id"] = None


@app.route("/api/work/<path:work_id>/regrade", methods=["POST"])
def api_work_regrade(work_id):
    """单作品精准 AI 重评（后台线程执行，支持切页/刷新后恢复状态，失败不清空原分）"""
    storage = get_storage()
    work = storage.get_work(work_id)
    if not work:
        return jsonify({"success": False, "error": "Work not found"}), 404

    with _regrade_task_lock:
        existing = _regrade_task_state["tasks"].get(work_id)
        if existing and existing.get("running"):
            return jsonify({
                "success": False,
                "error": "该作品正在 AI 重评中，请勿重复提交",
                "regrade_status": dict(existing),
            }), 409

        _regrade_task_state["seq"] += 1
        seq = _regrade_task_state["seq"]
        task_info = {
            "running": True,
            "status": "running",
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "error": "",
            "seq": seq,
        }
        _regrade_task_state["tasks"][work_id] = task_info

    worker = threading.Thread(
        target=_run_regrade_worker,
        args=(work_id, work["track"], seq),
        daemon=True,
    )
    worker.start()

    return jsonify({
        "success": True,
        "accepted": True,
        "regrade_status": dict(task_info),
    }), 202


# ==============================================================================
# 本地文件穿透（带严格目录白名单校验）
# ==============================================================================
@app.route("/api/open-folder", methods=["POST"])
def open_folder():
    path = (request.get_json(silent=True) or {}).get("folder_path", "")
    if not _is_path_allowed(path):
        return jsonify({"success": False, "error": "Access denied: path outside allowed data_dir"}), 403
    if not os.path.exists(path):
        return jsonify({"success": False, "error": "Folder not found"}), 404

    os.startfile(path)
    return jsonify({"success": True})


@app.route("/api/open-file", methods=["POST"])
def open_file():
    path = (request.get_json(silent=True) or {}).get("file_path", "")
    if not _is_path_allowed(path):
        return jsonify({"success": False, "error": "Access denied: path outside allowed data_dir"}), 403
    if not os.path.exists(path):
        return jsonify({"success": False, "error": "File not found"}), 404

    os.startfile(path)
    return jsonify({"success": True})


# ==============================================================================
# 媒体资源路由
# ==============================================================================
@app.route("/api/thumbnail/<path:work_id>")
def api_thumbnail(work_id):
    work = get_storage().get_work(work_id)
    if not work:
        abort(404)

    thumb_path = find_thumbnail(work["folder_path"], track=work["track"])
    if thumb_path and os.path.exists(thumb_path):
        return send_file(thumb_path)
    abort(404)


@app.route("/api/image/<path:work_id>/<int:slot_index>")
def api_image(work_id, slot_index):
    work = get_storage().get_work(work_id)
    if not work:
        abort(404)

    slots = find_effect_images(work["folder_path"], track=work["track"], onsite_meta=work.get("onsite_meta"))
    for slot in slots:
        if slot["index"] == slot_index and slot["path"] and os.path.exists(slot["path"]):
            return send_file(slot["path"])
    abort(404)


@app.route("/api/fbx/<path:work_id>")
def api_fbx(work_id):
    """按需提供学生 .fbx 文件供前端 Three.js 3D 交互白模预览"""
    work = get_storage().get_work(work_id)
    if not work:
        abort(404)

    stage = request.args.get("stage", "final")
    fbx_path = ""
    if work["track"] == "onsite":
        om = work.get("onsite_meta") or {}
        fbx_path = om.get("draft_fbx", "") if stage == "draft" else om.get("final_fbx", "")
    else:
        fbx_list = find_fbx_files(work["folder_path"])
        fbx_path = fbx_list[0] if fbx_list else ""

    if not fbx_path or not os.path.exists(fbx_path):
        abort(404)
    return send_file(fbx_path, mimetype="application/octet-stream", conditional=True)


@app.route("/api/video/<path:work_id>")
def api_video(work_id):
    work = get_storage().get_work(work_id)
    if not work:
        abort(404)
    video_path = find_video_file(work["folder_path"])
    if not video_path or not os.path.exists(video_path):
        abort(404)
    # 使用 Flask 原生 conditional=True 分块 Range 传输，杜绝大视频 OOM
    return send_file(video_path, conditional=True)


if __name__ == "__main__":
    import threading
    print(f"Starting 3D Scoring Web UI | Rubric: {settings.RUBRIC.name} | http://{settings.WEB_HOST}:{settings.WEB_PORT}")
    # 后台异步同步目录，确保 Web 服务秒级就绪不阻塞端口绑定
    threading.Thread(target=sync_disk_to_db, daemon=True).start()
    app.run(host=settings.WEB_HOST, port=settings.WEB_PORT, debug=settings.WEB_DEBUG)
